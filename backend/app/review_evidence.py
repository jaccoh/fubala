"""Evidence for the AI code review: changed tests, mutations, the ledger.

Pure functions apart from reading worktree files. The runner runs the tests and
the mutations (phase B) and records what happened here, from its own ledger:
the reviewer's words never count as evidence. `decide` turns the reviewer's
verdict plus the ledger into approved / rejected / incomplete.
"""

from __future__ import annotations

import ast
import fnmatch
import json
import math
import os
import re
import shlex
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .changed_lines import strip_diff_path
from .complexity_review import ComplexityRun
from .guardrails import path_denied, redact_output
from .move_check import MoveResult, changed_entries
from .review_methods import SEVERITIES

MAX_MUTATIONS = 2
OUTPUT_TAIL = 1500

# mutation outcomes
SURVIVED = "survived"
KILLED = "killed"
TIMEOUT = "timeout"
NOT_RUN = "not run"

_TEST_DIRS = {"tests"}
_TEST_GLOBS = ("test_*.py", "*_test.py", "*.test.ts", "*.test.tsx", "*.spec.ts", "*.spec.tsx")


def is_test_file(path: str) -> bool:
    p = PurePosixPath(path.replace("\\", "/"))
    if any(part in _TEST_DIRS for part in p.parts[:-1]):
        return True
    return any(fnmatch.fnmatch(p.name, g) for g in _TEST_GLOBS)


def changed_files(diff_text: str) -> list[str]:
    """Paths added or modified in a unified diff, in order. Deleted files
    (`+++ /dev/null`) are left out; binary changes carry no `+++` line."""
    paths: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            target = line[4:]
            if target.strip() == "/dev/null":
                continue
            path = strip_diff_path(target)
            if path and path not in paths:
                paths.append(path)
    return paths


_HEADER = re.compile(r"^diff --git a/(.*?) b/(.*)$", re.MULTILINE)


def diff_paths(diff_text: str) -> list[str]:
    """Every path with a `diff --git` header (deleted files included)."""
    out: list[str] = []
    for m in _HEADER.finditer(diff_text or ""):
        if m.group(2) not in out:
            out.append(m.group(2))
    return out


_FILES_OPENED = re.compile(r"^FILES OPENED:(.*)$", re.IGNORECASE | re.MULTILINE)


def parse_files_opened(text: str) -> set[str] | None:
    """The union of every `FILES OPENED:` line's comma-separated paths
    (whitespace, backticks and a leading `./`, `a/` or `b/` stripped), or
    None when there is no such line."""
    lines = _FILES_OPENED.findall(text or "")
    if not lines:
        return None
    opened: set[str] = set()
    for line in lines:
        for raw in line.split(","):
            path = raw.strip().strip("`").strip()
            if path[:2] in ("./", "a/", "b/"):
                path = path[2:]
            if path:
                opened.add(path)
    return opened


CHECKLIST_ITEMS = (
    "Correctness and edge cases",
    "Error handling",
    "Security",
    "Concurrency and idempotence",
    "Test quality",
    "Naming and duplication",
    "Docs drift",
    "Scope",
)


def checklist_missing(text: str) -> list[str]:
    """The `CHECKLIST_ITEMS` without a heading line (1-6 `#`, the item name,
    an optional `:`) in `text`, in checklist order."""
    return [
        item
        for item in CHECKLIST_ITEMS
        if not re.search(
            rf"^#{{1,6}}[ \t]*{re.escape(item)}[ \t]*:?[ \t]*$",
            text or "",
            re.IGNORECASE | re.MULTILINE,
        )
    ]


def changed_test_files(diff_text: str) -> list[str]:
    return [p for p in changed_files(diff_text) if is_test_file(p)]


def changed_source_lines(diff_text: str) -> list[tuple[str, int]]:
    """(path, line number) of every added line of a non-test file, without
    the blank and the comment-only lines."""
    _, added = changed_entries(diff_text or "")
    return [
        (path, lineno)
        for path, lineno, _text, key in added
        if path and key and not key.startswith(("#", "//")) and not is_test_file(path)
    ]


def changed_python_lines(diff_text: str) -> dict[str, list[int]]:
    """{path: [line number]} of the added lines of the non-test `.py` files
    (new-side numbers): `changed_source_lines`, grouped per file."""
    out: dict[str, list[int]] = {}
    for path, lineno in changed_source_lines(diff_text):
        if path.endswith(".py"):
            out.setdefault(path, []).append(lineno)
    return out


def mutation_count(n_lines: int, cfg: dict, truncated: bool = False) -> int:
    """How many generated mutations a diff of `n_lines` changed source lines
    gets: one per `lines_per_mutation`, within `min`..`max`. A truncated diff
    (its line count is unknown) gets `max`."""
    if truncated:
        return cfg["max"]
    return max(cfg["min"], min(cfg["max"], math.ceil(n_lines / cfg["lines_per_mutation"])))


def safe_relative(path: object) -> str | None:
    """The path when it is a plain relative path without `..`, else None."""
    if not isinstance(path, str) or not path.strip():
        return None
    path = path.strip()
    norm = path.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm) or norm.startswith("~"):
        return None
    if ".." in PurePosixPath(norm).parts or "\x00" in norm or norm.startswith("-"):
        return None
    return norm


_PY_RUNNERS = re.compile(r"\b(pytest|py\.test|python[\d.]*|unittest|tox|nox)\b")
_JS_RUNNERS = re.compile(r"\b(vitest|jest|mocha|npm|npx|pnpm|yarn|node|bun)\b")


_PY_COLLECT = ("test_*.py", "*_test.py")
_JS_COLLECT = tuple(f"*.{k}.{e}" for k in ("test", "spec") for e in ("ts", "tsx", "js", "jsx"))
_SCAN_SKIP = {".git", "node_modules", ".venv", "venv", "__pycache__", ".fubala-worktrees"}
_SCAN_MAX_FILES = 5000
_SCAN_MAX_BYTES = 1_000_000


def collectable(command: str, path: str) -> bool:
    """Whether the runner in `command` collects `path` by name: Python globs for
    a Python runner, JS globs for a JS runner, both for an unknown or mixed one."""
    py, js = bool(_PY_RUNNERS.search(command)), bool(_JS_RUNNERS.search(command))
    name = PurePosixPath(path).name
    globs: tuple[str, ...] = ()
    if py or not js:
        globs += _PY_COLLECT
    if js or not py:
        globs += _JS_COLLECT
    return any(fnmatch.fnmatch(name, g) for g in globs)


def helper_users(command: str, helpers: list[str], worktree: Path) -> list[str]:
    """Collectable files under `worktree` that mention a helper's file name."""
    root = Path(worktree)
    names = {PurePosixPath(h).name for h in helpers if h}
    if not names or not root.is_dir():
        return []
    found: set[str] = set()
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SCAN_SKIP]
        for fn in filenames:
            if not collectable(command, fn):
                continue
            if scanned >= _SCAN_MAX_FILES:
                return sorted(found)
            scanned += 1
            f = Path(dirpath) / fn
            try:
                if f.stat().st_size > _SCAN_MAX_BYTES:
                    continue
                text = f.read_text(errors="ignore")
            except OSError:
                continue
            if any(n in text for n in names):
                found.add(f.relative_to(root).as_posix())
    return sorted(found)


def select_tests(command: str, files: list[str], worktree: Path) -> list[str]:
    """Collectable files from `files`, then the collectable files that mention
    the others (helpers), deduplicated in order."""
    direct = [f for f in files if collectable(command, f)]
    rest = [f for f in files if not collectable(command, f)]
    extra = helper_users(command, rest, worktree) if rest else []
    return list(dict.fromkeys([*direct, *extra]))


def short_review_run(
    command: str,
    changed_tests: list[str],
    mutations: list[Mutation],
    worktree: Path,
    frontend: bool,
) -> bool:
    """False when a mutation would run the whole suite: a test command, no
    changed tests and a backend mutation without collectable tests."""
    if not command or changed_tests:
        return True
    return all(
        select_tests(command, m.tests, worktree)
        for m in mutations
        if not (frontend and is_frontend_source(m.path))
    )


@dataclass
class TestPath:
    """What `resolve_test_paths` made of one path: unchanged (`new == old`),
    repaired (another `new`) or wrong (`new` is None, with its candidates)."""

    old: str
    new: str | None
    candidates: list[str] = field(default_factory=list)


def resolve_test_paths(tests: list[str], worktree: Path, command: str = "") -> list[TestPath]:
    """One `TestPath` per entry of `tests`. A path that exists from the
    `worktree` root, or under the directory a `cd <dir> &&` command starts in,
    is unchanged; else the only test file ending in it repairs it. A `::test`
    suffix is kept."""
    root = Path(worktree)
    cd = re.match(r"\s*cd\s+([^\s;&|]+)\s*&&", command)
    bases = [root, root / cd.group(1).strip("'\"")] if cd else [root]
    files = {t: t.partition("::")[0] for t in tests}
    found: dict[str, list[str]] = {
        f: [] for f in files.values() if not any((base / f).exists() for base in bases)
    }
    if found:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _SCAN_SKIP]
            for fn in filenames:
                rel = (Path(dirpath) / fn).relative_to(root).as_posix()
                if not is_test_file(rel):
                    continue
                for f, matches in found.items():
                    if rel.endswith(f"/{f}"):
                        matches.append(rel)
    results = []
    for test, f in files.items():
        matches = sorted(found.get(f, []))
        if f not in found:
            results.append(TestPath(test, test))
        elif len(matches) == 1:
            results.append(TestPath(test, matches[0] + test[len(f):]))
        else:
            results.append(TestPath(test, None, matches))
    return results


def resolve_entry_tests(
    entries: list[dict], worktree: Path, command: str, frontend: bool
) -> tuple[list[dict], list[TestPath]]:
    """The first MAX_MUTATIONS `entries` with their repaired `tests`, and every
    path that was repaired or is wrong (a wrong one stays as given). Frontend
    source mutations ignore `tests` and stay as they are."""
    out: list[dict] = []
    changed: dict[str, TestPath] = {}
    for entry in entries[:MAX_MUTATIONS]:
        tests = _clean_tests(entry.get("tests"))
        path = safe_relative(entry.get("path"))
        if tests and not (frontend and path and is_frontend_source(path)):
            results = resolve_test_paths(tests, worktree, command)
            changed.update({r.old: r for r in results if r.new != r.old})
            entry = {**entry, "tests": [r.new or r.old for r in results]}
        out.append(entry)
    return out, list(changed.values())


def scope_command(command: str, tests: list[str]) -> str:
    """The test command scoped to `tests` (shlex-quoted argv appended)."""
    return " ".join([command, *(shlex.quote(t) for t in tests)]) if tests else command


# ---- diff coverage ------------------------------------------------------------

_COVERAGE_DATA = ".fubala-diffcov"
COVERAGE_MISSING = ("No module named coverage", "coverage: not found")
# from the worktree root; the test command may `cd` one level down first
COVERAGE_CLEANUP = f"find . -maxdepth 3 -name '{_COVERAGE_DATA}*' -type f -delete"


@dataclass
class DiffCoverage:
    percent: float
    uncovered: list[tuple[str, int]]  # (path, line), changed and not executed
    passed: bool
    total: int = 0  # changed lines coverage counts as executable
    min_percent: float = 0
    note: str = ""


_XDIST_ARGS_RE = re.compile(
    r"(?<!\S)(?:-n|--numprocesses|--maxprocesses)(?:=|\s+)?(?:auto|logical|\d+)(?!\S)"
)


def coverage_commands(command: str) -> tuple[str, str, str] | None:
    """(probe, wrapped, report) for a test command with a `pytest` token:
    `coverage --version`, the command run under `coverage run`, and the JSON
    report on stdout. None when the command has no `pytest` token. The wrapped
    run loses the xdist flags: `coverage run` does not measure the workers."""
    tokens = command.split()
    if "pytest" not in tokens:
        return None
    at = tokens.index("pytest")
    prefix = tokens[:at]
    run = f"coverage run --source=. --data-file={_COVERAGE_DATA} -m pytest"
    args = _XDIST_ARGS_RE.sub("", " ".join(tokens[at + 1 :])).split()
    report = (
        f"coverage json --data-file={_COVERAGE_DATA} -o {_COVERAGE_DATA}.json -q "
        f"&& cat {_COVERAGE_DATA}.json"
    )
    return (
        " ".join([*prefix, "coverage --version"]),
        " ".join([*prefix, run, *args]),
        " ".join([*prefix, report]),
    )


def _coverage_file(path: str, files: dict) -> dict | None:
    """The coverage JSON entry of a diff path: the key equal to it, or the
    longest key that matches it by path suffix on a `/` boundary."""
    best = None
    for key in files:
        norm = str(key).replace("\\", "/")
        if norm == path or path.endswith("/" + norm) or norm.endswith("/" + path):
            if best is None or len(norm) > len(str(best)):
                best = key
    entry = files.get(best) if best is not None else None
    return entry if isinstance(entry, dict) else None


def diff_coverage(
    changed: dict[str, list[int]], coverage_json: dict, min_percent: float
) -> DiffCoverage:
    """Coverage of the changed lines from a `coverage json` report. A changed
    line counts only when the report lists it as executed or missing."""
    files = coverage_json.get("files")
    files = files if isinstance(files, dict) else {}
    total = 0
    uncovered: list[tuple[str, int]] = []
    for path, lines in changed.items():
        entry = _coverage_file(path, files) or {}
        executed = set(entry.get("executed_lines") or ())
        missing = set(entry.get("missing_lines") or ())
        for lineno in lines:
            if lineno in executed:
                total += 1
            elif lineno in missing:
                total += 1
                uncovered.append((path, lineno))
    if not total:
        return DiffCoverage(100.0, [], True, 0, min_percent, "no changed executable lines")
    percent = 100.0 * (total - len(uncovered)) / total
    return DiffCoverage(percent, uncovered, percent >= min_percent, total, min_percent)


# ---- frontend (vitest) ------------------------------------------------------

_FRONTEND_DIR = "frontend/"


def is_frontend_test(path: str) -> bool:
    p = path.replace("\\", "/")
    return p.startswith(_FRONTEND_DIR) and p.endswith((".test.ts", ".test.tsx"))


def is_frontend_source(path: str) -> bool:
    p = path.replace("\\", "/")
    return p.startswith(_FRONTEND_DIR) and p.endswith((".ts", ".tsx")) and not is_test_file(p)


def related_frontend_tests(
    path: str, changed_frontend_tests: list[str], worktree: Path
) -> list[str]:
    """The sibling `<stem>.test.ts(x)` of a frontend source file when it exists
    in the worktree, else every changed frontend test file."""
    stem = PurePosixPath(path.replace("\\", "/")).with_suffix("")
    siblings = [f"{stem}.test{ext}" for ext in (".ts", ".tsx")]
    found = [s for s in siblings if (Path(worktree) / s).is_file()]
    return found or list(changed_frontend_tests)


def frontend_command(tests: list[str], force_install: bool = False) -> str:
    """vitest on `tests`, run from `frontend/` (vitest takes its arguments as
    filters, so the paths are relative to it). `npm ci` runs when node_modules
    is missing, or always with `force_install` (a changed lock file)."""
    install = "npm ci --prefer-offline"
    if not force_install:
        install = f"{{ test -d node_modules || {install}; }}"
    files = [shlex.quote(t.replace("\\", "/").removeprefix(_FRONTEND_DIR)) for t in tests]
    return " ".join([f"cd frontend && {install} && npx vitest run", *files])


# ---- MUTATIONS block --------------------------------------------------------

_MARKER = re.compile(r"^[ \t]*(?:#+[ \t]*)?\**MUTATIONS\**[ \t]*:?[ \t]*$", re.MULTILINE)


def parse_mutations(text: str) -> tuple[bool, list[dict]]:
    """(block found, entries as written). The block is a `MUTATIONS` line
    followed by a JSON array (fenced or bare); the last such block wins. An
    unreadable array counts as found-but-empty."""
    marks = list(_MARKER.finditer(text or ""))
    if not marks:
        return False, []
    rest = text[marks[-1].end():]
    start = rest.find("[")
    if start < 0:
        return True, []
    try:
        data, _ = json.JSONDecoder().raw_decode(rest[start:])
    except ValueError:
        return True, []
    if not isinstance(data, list):
        return True, []
    return True, [e for e in data if isinstance(e, dict)]


def strip_mutations(text: str) -> str:
    """The review text without its trailing MUTATIONS block."""
    marks = list(_MARKER.finditer(text or ""))
    return text[: marks[-1].start()].rstrip() if marks else text


@dataclass
class Mutation:
    path: str
    line: int
    original: str
    replacement: str
    tests: list[str] = field(default_factory=list)
    stated_line: int | None = None  # set only when the line was adjusted
    generated: bool = False  # built by the runner, not picked by the reviewer


def _clean_tests(raw: object) -> list[str]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        rel = safe_relative(item) if isinstance(item, str) else None
        if rel and rel not in out:
            out.append(rel)
    return out


def _split_line(data: bytes, line: int) -> tuple[list[bytes], bytes, bytes] | None:
    lines = data.splitlines(keepends=True)
    if not 1 <= line <= len(lines):
        return None
    raw = lines[line - 1]
    body = raw.rstrip(b"\r\n")
    return lines, body, raw[len(body):]


def validate_mutation(
    entry: dict, worktree: Path, deny_globs: tuple[str, ...] = ()
) -> tuple[Mutation | None, bytes | None, str | None]:
    """(mutation, mutated file bytes, None) or (None, None, refusal reason)."""
    path = safe_relative(entry.get("path"))
    if path is None:
        return None, None, "path is absolute, contains '..' or is empty"
    if path_denied(path, deny_globs):
        return None, None, "path matches a deny glob"
    # test-support files (conftest.py, helpers under tests/) are valid targets
    if any(fnmatch.fnmatch(PurePosixPath(path).name, g) for g in _TEST_GLOBS):
        return None, None, "test files cannot be mutated"
    line = entry.get("line")
    if isinstance(line, bool) or not isinstance(line, int):
        return None, None, "line is not an integer"
    original, replacement = entry.get("original"), entry.get("replacement")
    if not isinstance(original, str) or not isinstance(replacement, str):
        return None, None, "original and replacement must be strings"
    if "\n" in replacement or "\r" in replacement:
        return None, None, "replacement spans more than one line"
    if replacement == original:
        return None, None, "replacement equals original"
    root = worktree.resolve()
    target = (root / path).resolve()
    if root not in target.parents or not target.is_file():
        return None, None, "path is not a file inside the worktree"
    try:
        data = target.read_bytes()
        parts = _split_line(data, line)
        if parts is None:
            return None, None, f"line {line} is outside the file"
        lines, body, eol = parts
        found = line
        if body.decode("utf-8") != original:
            texts = [raw.rstrip(b"\r\n").decode("utf-8") for raw in lines]
            lo, hi = max(1, line - 10), min(len(lines), line + 10)
            near = [n for n in range(lo, hi + 1) if texts[n - 1] == original]
            if not near:
                near = [n for n, t in enumerate(texts, 1) if t == original]
            if len(near) > 1:
                return None, None, (
                    f"original matches {len(near)} lines and not line {line} of {path}"
                )
            if not near:
                return None, None, (
                    f"original was not found near line {line} or anywhere in {path}"
                )
            found = near[0]
            body = lines[found - 1].rstrip(b"\r\n")
            eol = lines[found - 1][len(body):]
        lines[found - 1] = replacement.encode("utf-8") + eol
    except (OSError, UnicodeError):
        return None, None, "file is not readable text"
    mutation = Mutation(
        path, found, original, replacement, _clean_tests(entry.get("tests")),
        stated_line=line if found != line else None,
    )
    return mutation, b"".join(lines), None


# ---- generated mutations ----------------------------------------------------

_COMPARE_SWAPS = {
    ast.Eq: (rb"==", b"!="),
    ast.NotEq: (rb"!=", b"=="),
    ast.Lt: (rb"<", b">="),
    ast.GtE: (rb">=", b"<"),
    ast.Gt: (rb">", b"<="),
    ast.LtE: (rb"<=", b">"),
    ast.In: (rb"\bin\b", b"not in"),
    ast.NotIn: (rb"\bnot\s+in\b", b"in"),
    ast.Is: (rb"\bis\b", b"is not"),
    ast.IsNot: (rb"\bis\s+not\b", b"is"),
}
_BOOL_SWAPS = {ast.And: (rb"\band\b", b"or"), ast.Or: (rb"\bor\b", b"and")}


def _swap_between(
    lines: list[bytes], left: ast.expr, right: ast.expr, swap: tuple[bytes, bytes]
) -> bytes | None:
    """The line with the operator between two operands swapped; None when the
    operator is not on one line with both operand edges."""
    if left.end_lineno != right.lineno:
        return None
    line = lines[right.lineno - 1]
    start, end = left.end_col_offset, right.col_offset
    gap, n = re.subn(swap[0], swap[1], line[start:end], count=1)
    return line[:start] + gap + line[end:] if n else None


def _candidates(
    tree: ast.AST, lines: list[bytes], changed: set[int]
) -> list[tuple[int, int, int, bytes]]:
    """(category, line number, column, mutated line) for every mutable node on
    a changed line. Category 0 = guard or refusal, 1 = comparison, 2 = boolean."""
    # a function's closing `return` is its result, not an early refusal
    final = {
        id(f.body[-1])
        for f in ast.walk(tree)
        if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    out: list[tuple[int, int, int, bytes]] = []

    def add(category: int, lineno: int, col: int, new: bytes | None) -> None:
        if new is not None and lineno in changed:
            out.append((category, lineno, col, new))

    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            test = node.test
            if isinstance(node.body[0], (ast.Raise, ast.Return)) and (
                test.lineno == test.end_lineno
            ):
                line = lines[test.lineno - 1]
                a, b = test.col_offset, test.end_col_offset
                add(0, test.lineno, a, line[:a] + b"not (" + line[a:b] + b")" + line[b:])
        elif isinstance(node, (ast.Raise, ast.Return)):
            early = isinstance(node, ast.Raise) or id(node) not in final
            if early and node.lineno == node.end_lineno:
                line = lines[node.lineno - 1]
                a, b = node.col_offset, node.end_col_offset
                add(0, node.lineno, a, line[:a] + b"pass" + line[b:])
        elif isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            for op, left, right in zip(node.ops, operands, operands[1:], strict=False):
                new = _swap_between(lines, left, right, _COMPARE_SWAPS[type(op)])
                add(1, right.lineno, left.end_col_offset, new)
        elif isinstance(node, ast.BoolOp):
            for left, right in zip(node.values, node.values[1:], strict=False):
                new = _swap_between(lines, left, right, _BOOL_SWAPS[type(node.op)])
                add(2, right.lineno, left.end_col_offset, new)
        elif (
            isinstance(node, ast.UnaryOp)
            and isinstance(node.op, ast.Not)
            and node.lineno == node.operand.lineno
        ):
            line = lines[node.lineno - 1]
            a, b = node.col_offset, node.operand.col_offset
            add(2, node.lineno, a, line[:a] + re.sub(rb"^not\s*", b"", line[a:b]) + line[b:])
    return sorted(out)


def generate_mutations(diff_text: str, worktree: Path, count: int) -> list[dict]:
    """At most `count` MUTATIONS-shaped entries (`tests: []`) on the changed
    lines of the diff's Python source files: negated guards and refusals
    turned into `pass`, then swapped comparisons, then swapped booleans;
    round-robin over the files within each of the three. One entry per line
    (a negated guard and its swapped comparison are the same mutant); a
    candidate whose mutated file no longer parses is dropped."""
    by_file: dict[str, set[int]] = {}
    for path, lineno in changed_source_lines(diff_text):
        if path.endswith(".py"):
            by_file.setdefault(path, set()).add(lineno)
    root = Path(worktree).resolve()
    files: list[tuple[str, list[bytes], list[tuple[int, int, int, bytes]]]] = []
    for path, changed in by_file.items():
        rel = safe_relative(path)
        target = (root / rel).resolve() if rel else None
        if target is None or root not in target.parents or not target.is_file():
            continue
        try:
            data = target.read_bytes()
            tree = ast.parse(data)
        except (OSError, SyntaxError, ValueError):
            continue
        lines = data.splitlines(keepends=True)
        files.append((path, lines, _candidates(tree, lines, changed)))
    out: list[dict] = []
    seen: set[tuple[str, int]] = set()
    for category in range(3):
        queues = [
            (path, lines, [c for c in found if c[0] == category])
            for path, lines, found in files
        ]
        for i in range(max((len(q) for _, _, q in queues), default=0)):
            for path, lines, queue in queues:
                if len(out) >= count:
                    return out
                if i >= len(queue) or (path, queue[i][1]) in seen:
                    continue
                _, lineno, _, new = queue[i]
                try:
                    ast.parse(b"".join([*lines[: lineno - 1], new, *lines[lineno:]]))
                    original = lines[lineno - 1].rstrip(b"\r\n").decode("utf-8")
                    replacement = new.rstrip(b"\r\n").decode("utf-8")
                except (SyntaxError, ValueError):
                    continue
                seen.add((path, lineno))
                out.append(
                    {
                        "path": path, "line": lineno, "original": original,
                        "replacement": replacement, "tests": [],
                    }
                )
    return out


# ---- ledger -----------------------------------------------------------------


@dataclass
class TestRun:
    __test__ = False  # not a pytest class

    command: str
    rc: int
    files: list[str]
    output: str = ""

    @property
    def completed(self) -> bool:
        return self.rc != 124

    @property
    def passed(self) -> bool:
        return self.rc == 0


@dataclass
class MutationRun:
    mutation: Mutation
    status: str  # survived | killed | timeout | not run
    rc: int
    command: str = ""
    output: str = ""
    reason: str = ""  # e.g. "memory cap"
    generated: bool = False
    frontend: bool = False  # ran through the frontend test command


@dataclass
class StaticRun:
    tool: str  # ruff | mypy | bandit | semgrep
    status: str  # ok | missing | error | timeout
    cause: str = ""
    # (path, line, code, message), changed lines only
    findings: list[tuple[str, int, str, str]] = field(default_factory=list)


@dataclass
class Ledger:
    test_run: TestRun | None = None
    mutations: list[MutationRun] = field(default_factory=list)
    refused: list[tuple[dict, str]] = field(default_factory=list)
    skipped: list[tuple[Mutation, str]] = field(default_factory=list)
    mutations_block: bool = False
    no_test_command: bool = False
    changed_tests: list[str] = field(default_factory=list)
    raw_changed_tests: list[str] = field(default_factory=list)
    baseline_from_mutations: bool = False
    # the full changed-test run timed out and `test_run` holds the files the
    # mutations name: (the timed-out command, the changed test files not run)
    full_timeout: tuple[str, list[str]] | None = None
    frontend_tests: list[str] = field(default_factory=list)
    frontend_test_run: TestRun | None = None
    frontend_lock_changed: bool = False
    over_budget: bool = False
    pod_unavailable: bool = False
    baseline_s: float | None = None
    mutation_timeout_s: float | None = None
    # runner-generated mutations: how many ran, how many the diff size asked
    # for (0 = method off, or nothing to mutate) and the changed source lines
    generated_count: int = 0
    generated_target: int = 0
    changed_source_lines: int = 0
    # changed files (diff_paths order) the reviewer's FILES OPENED lines leave
    # out; None when the review has no such line
    files_unopened: list[str] | None = None
    # merge stories: paths equal to one parent, left out of the review diff
    taken_over: list[str] = field(default_factory=list)
    # checklist items the reviewer's turns give no heading for
    checklist_missing: list[str] = field(default_factory=list)
    # move_only and refactor stories only; both unset = no MOVE CHECK section
    move_check: MoveResult | None = None
    move_check_off: bool = False
    # review_methods.static: off, or one run per tool (empty = not run)
    static_off: bool = False
    static: list[StaticRun] = field(default_factory=list)
    # review_methods.security: the same, for bandit and semgrep
    security_off: bool = False
    security: list[StaticRun] = field(default_factory=list)
    # review_methods.complexity: off, or one run per tool (empty = not run)
    complexity_off: bool = False
    complexity: list[ComplexityRun] = field(default_factory=list)
    # review_methods.diff_coverage: off, a result, or the cause there is none
    diff_coverage_off: bool = False
    diff_coverage: DiffCoverage | None = None
    diff_coverage_error: str = ""
    # every path the diff touches (diff_paths order)
    changed_paths: list[str] = field(default_factory=list)
    # the mutations' test paths that were repaired or are wrong
    test_paths: list[TestPath] = field(default_factory=list)

    @property
    def docs_only(self) -> bool:
        """The diff changes documentation only and no test file; comment-only
        code diffs stay out of this class."""
        return (
            bool(self.changed_paths)
            and all(is_doc_file(p) for p in self.changed_paths)
            and not (self.changed_tests or self.raw_changed_tests or self.frontend_tests)
        )

    @property
    def all_mutations_killed(self) -> bool:
        """True when there is at least one mutation (generated or hand-picked)
        and every one was killed; survived, timeout and "not run" all count as
        not killed."""
        return bool(self.mutations) and all(m.status == KILLED for m in self.mutations)

    @property
    def budget_note(self) -> str:
        base = f", baseline {self.baseline_s:.0f}s" if self.baseline_s is not None else ""
        return f"{(self.mutation_timeout_s or 0):.0f}s per run{base}"

    @property
    def has_mutation_result(self) -> bool:
        """A killed or survived hand-picked mutation; the generated ones have
        their own rule in `decide` and never stand in for the reviewer's."""
        return any(
            not m.generated and m.status in (SURVIVED, KILLED) for m in self.mutations
        )

    @property
    def any_timeout(self) -> bool:
        return any(m.status == TIMEOUT for m in self.mutations) or any(
            run is not None and run.rc == 124 for run in (self.test_run, self.frontend_test_run)
        )

    def no_test_work(self, test_command: str, valid: list[tuple[Mutation, bytes]]) -> bool:
        """True when phase B has no test command or nothing to run with it."""
        return not test_command or not (self.changed_tests or self.frontend_tests or valid)


def is_doc_file(path: str) -> bool:
    """A `*.md` file in any directory, or anything under `docs/`."""
    return path.endswith(".md") or path.startswith("docs/")


def mutation_status(rc: int) -> str:
    """Only pytest's exit code 1 (tests failed) proves a kill."""
    return {0: SURVIVED, 1: KILLED, 124: TIMEOUT}.get(rc, NOT_RUN)


def not_run_reason(rc: int, frontend: bool = False) -> str:
    if frontend:
        return f"the frontend test command stopped with exit code {rc}, which is not a test failure"
    return {
        2: "interrupted or collection error",
        3: "internal error",
        4: "usage error, such as a missing test path",
        5: "no tests collected",
    }.get(rc, f"exit code {rc} is not a test failure")


# ---- static findings (ruff, mypy) ---------------------------------------------

STATIC_COMMANDS = (
    ("ruff", "ruff check --output-format=json --no-fix"),
    (
        "mypy",
        "mypy --show-column-numbers --no-error-summary --no-color-output "
        "--follow-imports=silent",
    ),
)
_MYPY_LINE = re.compile(r"^(.+?):(\d+):\d+: error: (.*?)(?:\s+\[([\w-]+)\])?\s*$")


def python_paths(changed: dict[str, set[int]]) -> dict[str, set[int]]:
    """The entries of a changed-line map that ruff and mypy take: .py and
    .pyi paths."""
    return {p: n for p, n in changed.items() if p.endswith((".py", ".pyi"))}


def _changed_path(path: str, paths: Collection[str]) -> str:
    """`path` as the changed path it ends with (the tools may print absolute
    paths); unchanged when it matches none."""
    path = path.replace("\\", "/")
    if path in paths:
        return path
    for known in sorted(paths, key=len, reverse=True):
        if path.endswith("/" + known):
            return known
    return path


def parse_ruff(output: str, paths: Collection[str] = ()) -> list[tuple[str, int, str, str]] | None:
    """The findings of `ruff check --output-format=json`; None when the output
    holds no JSON array of findings."""
    for m in re.finditer(r"^\[", output or "", re.MULTILINE):
        try:
            data, _ = json.JSONDecoder().raw_decode(output[m.start():])
            return [
                (
                    _changed_path(item["filename"], paths),
                    int(item["location"]["row"]),
                    str(item.get("code") or "syntax"),
                    " ".join(str(item.get("message") or "").split()),
                )
                for item in data
            ]
        except (ValueError, TypeError, KeyError):
            continue
    return None


def parse_mypy(output: str, paths: Collection[str] = ()) -> list[tuple[str, int, str, str]]:
    """The `path:line:col: error: msg [code]` lines of mypy's output."""
    out = []
    for line in (output or "").splitlines():
        m = _MYPY_LINE.match(line)
        if m:
            out.append(
                (
                    _changed_path(m.group(1), paths),
                    int(m.group(2)),
                    m.group(4) or "error",
                    " ".join(m.group(3).split()),
                )
            )
    return out


def filter_findings(
    findings: list[tuple[str, int, str, str]], changed_map: dict[str, set[int]]
) -> list[tuple[str, int, str, str]]:
    """The findings on a changed line."""
    return [f for f in findings if f[1] in changed_map.get(f[0], ())]


def _tool_run(
    tool: str,
    rc: int,
    output: str,
    clean: tuple[int, ...],
    findings: Callable[[], list[tuple[str, int, str, str]] | None],
) -> StaticRun:
    """The status rules of a review tool's run: `findings` (the final list,
    or None when the output is unparseable) is called only on a clean rc."""
    if rc == 124:
        return StaticRun(tool, "timeout", "timed out")
    if rc in clean:
        found = findings()
        if found is not None:
            return StaticRun(tool, "ok", "", found)
    if rc == 127 or "not found" in (output or "") or "No module named" in (output or ""):
        return StaticRun(tool, "missing", "tool not found")
    return StaticRun(
        tool, "error", "unparseable output" if rc in clean else f"failed (rc {rc})"
    )


def static_run(tool: str, rc: int, output: str, changed_map: dict[str, set[int]]) -> StaticRun:
    """One tool's run as a ledger entry: its findings on changed lines, or why
    it gave none (missing, timeout, error)."""

    def findings() -> list[tuple[str, int, str, str]] | None:
        if tool == "ruff":
            found = parse_ruff(output, changed_map)
        else:
            # rc 1 without an error line is not mypy reporting findings
            found = parse_mypy(output, changed_map) or (None if rc else [])
        return None if found is None else filter_findings(found, changed_map)

    return _tool_run(tool, rc, output, (0, 1), findings)


# ---- security findings (bandit, semgrep) --------------------------------------

SECURITY_COMMANDS = (
    ("bandit", "bandit -f json -q"),  # changed .py paths only
    # p/default: `--config auto` cannot run with metrics off
    ("semgrep", "semgrep scan --json --quiet --metrics=off --config p/default"),
)
_SEVERITY = {"LOW": "low", "INFO": "low", "MEDIUM": "medium", "WARNING": "medium"}


def _json_results(output: str) -> list | None:
    """The `results` list of the JSON object in a tool's output; None when
    there is none."""
    for m in re.finditer(r"^\{", output or "", re.MULTILINE):
        try:
            data, _ = json.JSONDecoder().raw_decode(output[m.start():])
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("results"), list):
            return data["results"]
    return None


def _severity(raw: object) -> str:
    # HIGH, ERROR and anything unknown count as high: never hidden by the threshold
    return _SEVERITY.get(str(raw).upper(), "high")


def parse_bandit(output: str, paths: Collection[str] = ()) -> (
    list[tuple[str, int, str, str]] | None
):
    """The findings of `bandit -f json -q`, the severity in the code field
    (`B602/high`); None when the output is not bandit's JSON."""
    results = _json_results(output)
    if results is None:
        return None
    try:
        return [
            (
                _changed_path(item["filename"], paths),
                int(item["line_number"]),
                f"{item['test_id']}/{_severity(item['issue_severity'])}",
                " ".join(str(item.get("issue_text") or "").split()),
            )
            for item in results
        ]
    except (ValueError, TypeError, KeyError):
        return None


def parse_semgrep(output: str, paths: Collection[str] = ()) -> (
    list[tuple[str, int, str, str]] | None
):
    """The findings of `semgrep scan --json`, the severity in the code field
    (INFO = low, WARNING = medium, ERROR = high); None when the output is not
    semgrep's JSON."""
    results = _json_results(output)
    if results is None:
        return None
    try:
        return [
            (
                _changed_path(item["path"], paths),
                int(item["start"]["line"]),
                f"{item['check_id']}/{_severity(item['extra']['severity'])}",
                " ".join(str(item["extra"].get("message") or "").split()),
            )
            for item in results
        ]
    except (ValueError, TypeError, KeyError):
        return None


def security_run(
    tool: str, rc: int, output: str, changed_map: dict[str, set[int]], min_severity: str
) -> StaticRun:
    """One security tool's run as a ledger entry, with the status rules of
    `static_run`: its findings on changed lines at or above `min_severity`,
    or why it gave none (missing, timeout, error)."""

    def findings() -> list[tuple[str, int, str, str]] | None:
        parse = parse_bandit if tool == "bandit" else parse_semgrep
        found = parse(output, changed_map)
        if found is None:
            return None
        floor = SEVERITIES.index(min_severity)
        return [
            (*f[:3], redact_output(f[3]))
            for f in filter_findings(found, changed_map)
            if SEVERITIES.index(f[2].rsplit("/", 1)[1]) >= floor
        ]

    return _tool_run(tool, rc, output, (0, 1) if tool == "bandit" else (0,), findings)


@dataclass
class SessionFlags:
    timed_out: bool = False
    turn_cap: bool = False


_VERDICT_WORDS = {
    "approved": "APPROVED",
    "rejected": "CHANGES REQUESTED",
    "incomplete": "INCOMPLETE",
}


def verdict_line(verdict: str, reason: str | None = None) -> str:
    """The canonical verdict line for a stored verdict."""
    line = f"VERDICT: {_VERDICT_WORDS[verdict]}"
    reason = " ".join((reason or "").split())
    return f"{line} - {reason}" if reason and verdict != "approved" else line


def set_verdict_line(text: str, line: str) -> str:
    """Replace the last `VERDICT:` line of `text`, or append `line`."""
    lines = text.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].strip().upper().startswith("VERDICT:"):
            lines[i] = line
            return "\n".join(lines)
    return f"{text.rstrip()}\n\n{line}" if text.strip() else line


def decide(
    verdict: str | None, ledger: Ledger, flags: SessionFlags, reason: str | None = None
) -> tuple[str, str | None]:
    """(approved | rejected | incomplete, cause). A rejection stands on the
    reviewer's word (it cannot wave a bad diff through), so missing evidence
    only downgrades an approval; a session that never finished has no usable
    verdict either way. A reviewer's own `incomplete` stands with its
    `reason` as the cause."""
    if flags.timed_out:
        return "incomplete", "the review session timed out"
    if flags.turn_cap:
        return "incomplete", "the review session hit its turn / tool-call cap"
    if verdict == "incomplete":
        return "incomplete", reason or "the reviewer reported missing evidence"
    if verdict == "rejected":
        return "rejected", None
    if ledger.pod_unavailable:
        return "incomplete", "the worker pod was unavailable twice; no evidence could be run"
    if ledger.files_unopened:
        return "incomplete", "FILES OPENED omits: " + ", ".join(ledger.files_unopened)
    if ledger.files_unopened is None:
        return "incomplete", "no FILES OPENED block"
    for static in ledger.static:
        if static.status != "ok":
            return "incomplete", f"static: {static.tool} {static.cause}"
    for security in ledger.security:
        if security.status != "ok":
            return "incomplete", f"security: {security.tool} {security.cause}"
    for run in ledger.complexity:
        if run.status != "ok":
            return "incomplete", f"complexity: {run.tool} {run.cause}"
    if ledger.no_test_command:
        return "incomplete", "the project has no test command"
    if ledger.over_budget:
        return "incomplete", "the evidence phase ran over its time budget"
    runs = [run for run in (ledger.test_run, ledger.frontend_test_run) if run is not None]
    if any(run.rc == 124 for run in runs):
        return "incomplete", "a test or mutation run timed out"
    if (
        any(m.status == TIMEOUT for m in ledger.mutations)
        and not ledger.has_mutation_result
    ):
        return (
            "incomplete",
            f"a mutation run timed out: budget too small ({ledger.budget_note})",
        )
    if ledger.docs_only and not runs:
        # no test or mutation can apply to a documentation-only diff
        if verdict != "approved":
            return "incomplete", "the reviewer gave no verdict"
        if ledger.checklist_missing:
            return "incomplete", "checklist omits: " + ", ".join(ledger.checklist_missing)
        return "approved", None
    if not ledger.mutations_block:
        return "incomplete", "the reviewer gave no MUTATIONS block"
    if all(m.generated for m in ledger.mutations):
        if ledger.skipped:
            return "incomplete", f"mutations skipped: {ledger.skipped[0][1]}"
        return "incomplete", "every mutation entry was refused"
    not_run = [m for m in ledger.mutations if not m.generated and m.status == NOT_RUN]
    if not_run and not ledger.has_mutation_result:
        first = not_run[0]
        return "incomplete", f"no mutation ran: {not_run_reason(first.rc, first.frontend)}"
    if ledger.generated_target > 0 and not any(
        m.generated and m.status in (SURVIVED, KILLED) for m in ledger.mutations
    ):
        return "incomplete", "mutation method produced no killed or survived result"
    if verdict != "approved":
        return "incomplete", "the reviewer gave no verdict"
    if not runs:
        # no changed test file: existing tests must kill every mutation
        if (
            ledger.changed_tests or ledger.raw_changed_tests or ledger.frontend_tests
            or not ledger.all_mutations_killed
        ):
            return "incomplete", "approved without a completed changed-test run"
    elif not all(run.completed for run in runs):
        return "incomplete", "approved without a completed changed-test run"
    if not all(run.passed for run in runs):
        return "incomplete", "approved while the changed tests fail"
    if not ledger.has_mutation_result:
        return "incomplete", "approved without a killed or survived mutation"
    if ledger.checklist_missing:
        return "incomplete", "checklist omits: " + ", ".join(ledger.checklist_missing)
    if not ledger.diff_coverage_off and ledger.diff_coverage_error:
        return "incomplete", f"diff coverage: {ledger.diff_coverage_error}"
    cov = ledger.diff_coverage
    if not ledger.diff_coverage_off and cov is not None and not cov.passed:
        return (
            "rejected",
            f"diff coverage {cov.percent:.1f}% < {cov.min_percent:g}%: "
            + ", ".join(f"{path}:{lineno}" for path, lineno in cov.uncovered),
        )
    return "approved", None


def _tail(text: str) -> str:
    text = redact_output((text or "").strip())
    return text[-OUTPUT_TAIL:]


def _run_state(run: TestRun) -> str:
    return "TIMED OUT" if run.rc == 124 else "PASSED" if run.passed else f"FAILED (rc {run.rc})"


def _tool_summary(tool: str, status: str, cause: str, count: int) -> str:
    return f"{tool}: {count} findings" if status == "ok" else f"{tool}: incomplete ({cause})"


def _full_timeout_note(ledger: Ledger) -> str:
    if ledger.full_timeout is None:
        return ""
    command, not_run = ledger.full_timeout
    return (
        f"the full changed-test run timed out (`{command}`); not run: "
        + (", ".join(not_run) or "none")
    )


def verdict_basis(decision: str, cause: str | None, ledger: Ledger) -> str:
    """One line on why the verdict is what it is."""
    basis = _basis(decision, cause, ledger)
    note = _full_timeout_note(ledger)
    return f"{basis}; {note}" if note else basis


def _basis(decision: str, cause: str | None, ledger: Ledger) -> str:
    if decision != "approved":
        return f"{decision}: {cause or 'reviewer rejected'}"
    runs = [run for run in (ledger.test_run, ledger.frontend_test_run) if run is not None]
    killed = sum(m.status == KILLED for m in ledger.mutations)
    if not runs and ledger.docs_only:
        return "approved: documentation only"
    if not runs:
        return (
            f"approved: no changed tests; {killed} of {len(ledger.mutations)} mutations killed "
            "by existing tests"
        )
    return f"approved: changed tests passed; {killed} of {len(ledger.mutations)} mutations killed"


def render_section(ledger: Ledger, cause: str | None = None, basis: str | None = None) -> str:
    """The `## Review evidence` section, from the ledger only."""
    lines = ["## Review evidence", ""]
    if basis:
        lines += [f"Basis: {basis}", ""]
    if cause:
        lines += [f"Result: **incomplete** ({cause})", ""]
    run = ledger.test_run
    if ledger.no_test_command:
        lines.append("- Changed tests: not run (the project has no test command)")
    elif run is None:
        lines.append(
            "- Changed tests: not run"
            + (" (no changed test files)" if not ledger.changed_tests else "")
        )
    else:
        state = _run_state(run)
        lines.append(
            f"- Changed tests: {state} - `{run.command}`"
            + (" (tests from the MUTATIONS block)" if ledger.baseline_from_mutations else "")
        )
        if run.output.strip():
            lines += ["", "```", _tail(run.output), "```", ""]
    if ledger.full_timeout is not None:
        lines.append(
            "- Only the test files the mutations name ran: " + _full_timeout_note(ledger)
        )
    run = ledger.frontend_test_run
    if run is not None:
        state = _run_state(run)
        lines.append(f"- Frontend changed tests: {state} - `{run.command}`")
        if run.output.strip():
            lines += ["", "```", _tail(run.output), "```", ""]
    if ledger.over_budget:
        lines.append("- Evidence phase ran over its time budget; remaining runs were skipped")
    if ledger.generated_target > 0:
        lines.append(
            f"- Generated mutations: {ledger.generated_count}/{ledger.generated_target} "
            f"({ledger.changed_source_lines} changed lines)"
        )
    for t in ledger.test_paths:
        if t.new is not None:
            lines.append(f"- Test path repaired: {t.old} -> {t.new}")
        elif t.candidates:
            lines.append(
                f"- Test path wrong: {t.old} matches {len(t.candidates)} files: "
                + ", ".join(t.candidates)
            )
        else:
            lines.append(f"- Test path wrong: {t.old} matches no file")
    for i, m in enumerate(ledger.mutations, 1):
        mu = m.mutation
        reason = m.reason
        if m.status == TIMEOUT:
            reason = f"timeout - budget too small ({ledger.budget_note})"
        elif m.status == NOT_RUN:
            reason = not_run_reason(m.rc, m.frontend)
        label = NOT_RUN if m.status == TIMEOUT else m.status
        status = f"**{label}**" + (f" ({reason})" if reason else "")
        lines.append(
            f"- Mutation {i}: {status} (rc {m.rc}) `{mu.path}:{mu.line}` "
            f"`{mu.original.strip()}` -> `{mu.replacement.strip()}`"
            + (f" (line adjusted {mu.stated_line} -> {mu.line})" if mu.stated_line else "")
            + (" (generated)" if m.generated else "")
        )
        if m.command:
            lines.append(f"  - tests: `{m.command}`")
    for mu, reason in ledger.skipped:
        lines.append(f"- Mutation skipped: `{mu.path}:{mu.line}` {reason}")
    for entry, reason in ledger.refused:
        lines.append(
            f"- Mutation refused: `{str(entry.get('path'))[:120]}` line "
            f"{str(entry.get('line'))[:10]}: {reason}"
        )
    if not ledger.mutations_block:
        lines.append("- No MUTATIONS block from the reviewer")
    if ledger.taken_over:
        lines.append(
            "- Taken over unchanged from one parent of the merge: " + ", ".join(ledger.taken_over)
        )
    if ledger.files_unopened:
        lines.append("- Files not read: " + ", ".join(ledger.files_unopened))
    move = ledger.move_check
    if ledger.move_check_off or move is not None:
        lines += ["", "### MOVE CHECK", ""]
        if ledger.move_check_off:
            lines.append("off (review_methods.move_check.enabled = false)")
        elif move.over_budget:
            lines.append("incomplete (move check over its work budget; blocks move_only)")
        elif move.incomplete:
            lines.append("incomplete (diff truncated; blocks move_only)")
        elif not move.non_move:
            lines.append("0 non-move lines")
        else:
            lines += [
                f"- `{path}:{lineno} {side} {text.strip()}`"
                for path, side, lineno, text in move.non_move
            ]
    lines += ["", "### STATIC FINDINGS", ""]
    if ledger.static_off:
        lines.append("off (review_methods.static.enabled = false)")
    elif not ledger.static:
        lines.append("not run")
    for static in ledger.static:
        lines.append(
            _tool_summary(static.tool, static.status, static.cause, len(static.findings))
        )
    lines += [
        f"- `{path}:{lineno} {code} {message}`"
        for static in ledger.static
        for path, lineno, code, message in static.findings
    ]
    lines += ["", "### SECURITY FINDINGS", ""]
    if ledger.security_off:
        lines.append("off (review_methods.security.enabled = false)")
    elif not ledger.security:
        lines.append("not run")
    for security in ledger.security:
        lines.append(
            f"{security.tool}: {len(security.findings)} findings"
            if security.status == "ok"
            else f"{security.tool}: incomplete ({security.cause})"
        )
        lines += [
            f"- `{path}:{lineno} {code} {message}`"
            for path, lineno, code, message in security.findings
        ]
    lines += ["", "### COMPLEXITY", ""]
    if ledger.complexity_off:
        lines.append("off (review_methods.complexity.enabled = false)")
    elif not ledger.complexity:
        lines.append("not run")
    for run in ledger.complexity:
        lines.append(_tool_summary(run.tool, run.status, run.cause, len(run.findings)))
    lines += [
        f"- `{path}:{lineno} {text}`"
        for run in ledger.complexity
        for path, lineno, text in run.findings
    ]
    cov = ledger.diff_coverage
    if ledger.diff_coverage_off or ledger.diff_coverage_error or cov is not None:
        lines += ["", "### DIFF COVERAGE", ""]
        if ledger.diff_coverage_off:
            lines.append("off (review_methods.diff_coverage.enabled = false)")
        elif ledger.diff_coverage_error:
            lines.append(f"incomplete ({ledger.diff_coverage_error})")
        else:
            lines.append(
                f"{cov.percent:.1f}% of {cov.total} changed lines (min {cov.min_percent:g}%)"
                + (f" - {cov.note}" if cov.note else "")
            )
            lines += [f"- `{path}:{lineno}`" for path, lineno in cov.uncovered]
    return "\n".join(lines).rstrip() + "\n"
