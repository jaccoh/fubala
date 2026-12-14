"""Dead code and complexity growth in the code review (`review_methods.complexity`).

The functions here are pure: they parse the output of radon (`cc -j`), lizard
(`--csv`) and vulture, and compare cyclomatic complexity (CC) per function,
base against head. The runner runs the tools and puts the runs in the review
ledger.

Functions are matched by qualified name within a file (two functions of one
name: in source order). A renamed function therefore counts as new, with a
base CC of 1; this is accepted.
"""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field

TOOL_TIMEOUT_S = 120
VULTURE_EXCLUDE_DIRS = (".venv", "node_modules", ".fubala-worktrees")
# the extensions lizard measures (`lizard_languages`), without .py: radon has it
LIZARD_EXTENSIONS = frozenset(
    ".R .c .cbl .cc .cjs .cob .cobol .cpp .cs .cxx .dart .erl .es .escript .f .f03 .f08 "
    ".f70 .f90 .f95 .for .fpp .fs .fsx .ftn .gd .go .h .hh .hpp .hrl .java .js .jsx .kt "
    ".kts .lua .m .mjs .ml .mm .php .pl .pm .r .rb .rs .scala .sol .st .swift .ts .tsx "
    ".vue .zig".split()
)
_OK_CODES = {"radon": (0,), "lizard": (0, 1), "vulture": (0, 1, 3)}
_VULTURE_LINE = re.compile(r"^(.+?):(\d+): (.+)$")

# path -> its functions as (qualified name, cc, first line, last line); None =
# the file did not parse
Functions = dict[str, list[tuple[str, int, int, int]] | None]


@dataclass
class ComplexityRun:
    tool: str  # vulture | radon | lizard
    status: str  # ok | missing | error | timeout
    cause: str = ""
    # (path, line, text), changed lines and changed functions only; text is
    # `vulture <message>` or `<name> cc <base> -> <head>`
    findings: list[tuple[str, int, str]] = field(default_factory=list)


def _radon_blocks(blocks: list[dict], prefix: str = "") -> Iterator[tuple[str, int, int, int]]:
    for block in blocks:
        if block.get("type") == "class":
            continue  # radon lists its methods at the top level too
        owner = f"{block['classname']}." if block.get("classname") else ""
        name = f"{prefix}{owner}{block['name']}"
        yield name, int(block["complexity"]), int(block["lineno"]), int(block["endline"])
        yield from _radon_blocks(block.get("closures") or [], f"{name}.")


def parse_radon(output: str) -> Functions | None:
    """The functions of `radon cc -j`; None when the output is not its JSON."""
    try:
        data = json.loads(output or "")
        if not isinstance(data, dict):
            return None
        return {
            path: None if isinstance(blocks, dict) else list(_radon_blocks(blocks))
            for path, blocks in data.items()
        }
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def parse_lizard(output: str) -> Functions | None:
    """The functions of `lizard --csv` (nloc, ccn, tokens, params, length,
    location, file, name, long name, start, end); None on any other line."""
    out: dict[str, list[tuple[str, int, int, int]]] = {}
    try:
        for row in csv.reader((output or "").splitlines()):
            if row:
                out.setdefault(row[6], []).append((row[7], int(row[1]), int(row[9]), int(row[10])))
    except (csv.Error, ValueError, IndexError):
        return None
    return dict(out)


def parse_vulture(output: str) -> list[tuple[str, int, str]] | None:
    """The `path:line: message (N% confidence)` lines of vulture's output;
    None when a line has another shape. A `path:line: invalid syntax` line (a
    file vulture could not parse) is skipped."""
    out = []
    for line in (output or "").splitlines():
        if not line.strip():
            continue
        m = _VULTURE_LINE.match(line)
        if not m:
            return None
        if m.group(3).endswith("% confidence)"):
            out.append((m.group(1), int(m.group(2)), m.group(3)))
    return out


def cc_growth(
    base: Functions, head: Functions, changed_map: dict[str, set[int]], max_growth: int
) -> list[tuple[str, str, int, int, int]]:
    """(path, name, line, base cc, head cc) for every changed function whose
    CC grew by more than `max_growth`. A function is changed when its head
    line range holds a changed line; one that does not exist at base has base
    CC 1. A file that did not parse on either side is skipped."""
    out = []
    for path, functions in head.items():
        lines = changed_map.get(path)
        if not lines or functions is None or base.get(path, []) is None:
            continue
        before: dict[str, list[int]] = {}
        for name, cc, _line, _end in sorted(base.get(path) or [], key=lambda f: f[2]):
            before.setdefault(name, []).append(cc)
        seen: dict[str, int] = {}
        for name, cc, line, end in sorted(functions, key=lambda f: f[2]):
            nth = seen.get(name, 0)
            seen[name] = nth + 1
            old = before.get(name, [])
            base_cc = old[nth] if nth < len(old) else 1
            if cc - base_cc > max_growth and any(line <= n <= end for n in lines):
                out.append((path, name, line, base_cc, cc))
    return out


def _failed(tool: str, rc: int, output: str) -> ComplexityRun:
    """The non-ok run for a return code, the way `static_run` maps it."""
    if rc == 127 or "No module named" in (output or ""):
        return ComplexityRun(tool, "missing", "tool not found")
    if rc == 124:
        return ComplexityRun(tool, "timeout", "timed out")
    return ComplexityRun(
        tool, "error", "unparseable output" if rc in _OK_CODES[tool] else f"failed (rc {rc})"
    )


def vulture_run(rc: int, output: str, changed_map: dict[str, set[int]]) -> ComplexityRun:
    """The vulture run as a ledger entry: its findings on changed lines."""
    findings = parse_vulture(output) if rc in _OK_CODES["vulture"] else None
    if findings is None:
        return _failed("vulture", rc, output)
    return ComplexityRun(
        "vulture", "ok", "",
        [
            (path, line, f"vulture {message}")
            for path, line, message in findings
            if line in changed_map.get(path, ())
        ],
    )  # fmt: skip


def cc_run(
    tool: str,
    base: tuple[int, str] | None,
    head: tuple[int, str],
    changed_map: dict[str, set[int]],
    max_growth: int,
) -> ComplexityRun:
    """The radon or lizard run as a ledger entry, from its (rc, output) at
    base (None = no changed file exists at base) and at head."""
    parse = parse_radon if tool == "radon" else parse_lizard
    sides: list[Functions] = []
    for side in (base, head):
        if side is None:
            sides.append({})
            continue
        rc, output = side
        functions = parse(output) if rc in _OK_CODES[tool] else None
        if functions is None:
            return _failed(tool, rc, output)
        sides.append(functions)
    return ComplexityRun(
        tool, "ok", "",
        [
            (path, line, f"{name} cc {old} -> {new}")
            for path, name, line, old, new in cc_growth(*sides, changed_map, max_growth)
        ],
    )  # fmt: skip
