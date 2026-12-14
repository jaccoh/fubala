"""Public-repo hygiene scanner: private IPs, e-mails, paths, hostnames, secrets.

CLI: uv run python tests/hygiene_scan.py [--history] [--markdown]

A hit is (path, line, kind), never the matched text. The one exception is history mode
for kind `secret`, which shows the first 4 characters followed by an ellipsis.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[2]
ALLOWLIST = "public-repo-allowlist.txt"
BUILD_YAML = ".gitea/workflows/build.yaml"
EXTRA_ENV = "FUBALA_HYGIENE_EXTRA_PATTERNS"
CUTOFF_DATE = "2026-11-07"
SELF_EXEMPT = (
    "backend/tests/hygiene_scan.py",
    "backend/tests/test_public_repo_hygiene.py",
    ALLOWLIST,
    "docs/public-repo-audit.md",
)
SKIP_NAMES = ("package-lock.json",)
SKIP_SUFFIXES = (".lock",)

_OCTET = r"\d{1,3}"
_EXEMPT_DOMAIN = (
    r"(?:[\w-]+\.)*example\.(?:com|org|net)|(?:[\w-]+\.)+(?:example|test|invalid|localhost)"
)
PATTERNS: list[tuple[str, str]] = [
    (
        "ip",
        r"(?<![\d.])(?:10\." + _OCTET + r"\." + _OCTET + r"\." + _OCTET
        + r"|172\.(?:1[6-9]|2\d|3[01])\." + _OCTET + r"\." + _OCTET
        + r"|192\.168\." + _OCTET + r"\." + _OCTET
        + r"|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\." + _OCTET + r"\." + _OCTET
        + r")(?![\d.])",
    ),
    (
        "email",
        r"(?<![\w.%+-])[A-Za-z][\w.+-]*@(?!(?:" + _EXEMPT_DOMAIN + r")(?![\w-]))"
        r"[A-Za-z][\w-]*(?:\.[A-Za-z][\w-]*)+",
    ),
    ("path", r"(?<!\w)(?:/Users/[\w.-]+|/home/(?!(?:user|fubala)(?![\w.-]))[\w.-]+)"),
    ("hostname", r"\.svc\.cluster\.local\b|\.lan\b"),
    ("secret", r"ghp_|glpat-|sk-[A-Za-z0-9]{20,}|xox[bp]-|AKIA[0-9A-Z]{16}|BEGIN .*PRIVATE KEY"),
    ("secret", r"(?:token|password|secret|key)\s*[=:]\s*[A-Za-z0-9+/=]{20,}"),
]


class Hit(NamedTuple):
    path: str
    line: int
    kind: str


def internal_domain_pattern(build_yaml: Path) -> re.Pattern | None:
    """The `REG=` host of build.yaml minus its first label, matched case-insensitively."""
    try:
        text = build_yaml.read_text()
    except OSError:
        text = ""
    m = re.search(r'\bREG="([^"]+)"', text)
    if not m or "." not in m.group(1):
        print(f"warning: no REG= host in {build_yaml}; skipping internal-domain", file=sys.stderr)
        return None
    return re.compile(re.escape(m.group(1).split(".", 1)[1]), re.IGNORECASE)


def build_patterns(
    root: Path = ROOT, extra_file: str | None = None
) -> list[tuple[str, re.Pattern]]:
    pats = [(kind, re.compile(rx)) for kind, rx in PATTERNS]
    domain = internal_domain_pattern(root / BUILD_YAML)
    if domain:
        pats.append(("internal-domain", domain))
    extra = extra_file if extra_file is not None else os.environ.get(EXTRA_ENV)
    if extra:
        for raw in Path(extra).read_text().splitlines():
            if raw.strip() and not raw.lstrip().startswith("#"):
                pats.append(("external", re.compile(raw.strip())))
    return pats


def scan_text(text: str, patterns: list[tuple[str, re.Pattern]]) -> list[tuple[int, str, str]]:
    """(line, kind, matched value) for every hit; one per kind and line."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        seen = set()
        for kind, rx in patterns:
            m = rx.search(line)
            if m and kind not in seen:
                seen.add(kind)
                out.append((n, kind, m.group(0)))
    return out


def _skip(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name in SKIP_NAMES or name.endswith(SKIP_SUFFIXES)


def tracked_files(root: Path) -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True
    ).stdout
    return [p for p in out.decode().split("\0") if p]


def scan_tree(root: Path, patterns: list[tuple[str, re.Pattern]]) -> list[Hit]:
    """Hits in tracked text files; the self-exempt files are not scanned."""
    hits = []
    for path in tracked_files(root):
        if path in SELF_EXEMPT or _skip(path):
            continue
        try:
            data = (root / path).read_bytes()
        except OSError:
            continue
        if b"\0" in data:
            continue
        try:
            text = data.decode()
        except UnicodeDecodeError:
            continue
        hits += [Hit(path, n, kind) for n, kind, _ in scan_text(text, patterns)]
    return hits


def load_allowlist(root: Path) -> list[tuple[str, str, int | None, str]]:
    entries = []
    try:
        lines = (root / ALLOWLIST).read_text().splitlines()
    except OSError:
        return entries
    for raw in lines:
        body, _, reason = raw.partition("#")
        parts = body.split()
        if len(parts) < 2:
            continue
        line = int(parts[2]) if len(parts) > 2 else None
        entries.append((parts[0], parts[1], line, reason.strip()))
    return entries


def allow_reason(entries, hit: Hit) -> str | None:
    for glob, kind, line, reason in entries:
        if kind == hit.kind and fnmatch.fnmatch(hit.path, glob) and line in (None, hit.line):
            return reason
    return None


def unallowed(root: Path, hits: list[Hit]) -> list[Hit]:
    entries = load_allowlist(root)
    return [h for h in hits if allow_reason(entries, h) is None]


class HistoryHit(NamedTuple):
    commit: str
    date: str
    path: str
    line: int
    kind: str
    shown: str


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, errors="replace", check=True
    ).stdout


def scan_history(root: Path, patterns: list[tuple[str, re.Pattern]]) -> list[HistoryHit]:
    """Added lines of every commit, deduplicated by (file, kind, value hash), oldest kept."""
    if _git(root, "rev-parse", "--is-shallow-repository").strip() == "true":
        raise SystemExit("FUBALA_FAIL\nreason: shallow clone, history scan needs full history")
    log = _git(root, "log", "--all", "-p", "--format=%H%x09%cs")
    found: dict[tuple[str, str, str], HistoryHit] = {}
    commit = date = path = ""
    lineno = 0
    for raw in log.splitlines():
        m = re.fullmatch(r"([0-9a-f]{40})\t(\d{4}-\d\d-\d\d)", raw)
        if m:
            commit, date = m.groups()
            path = ""
        elif raw.startswith("+++ "):
            path = raw[6:] if raw.startswith("+++ b/") else ""
        elif raw.startswith("@@"):
            hm = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", raw)
            lineno = int(hm.group(1)) if hm else 0
        elif raw.startswith("+") and path and not _skip(path):
            for _, kind, value in scan_text(raw[1:], patterns):
                key = (path, kind, hashlib.sha1(value.encode()).hexdigest())
                shown = value[:4] + "…" if kind == "secret" else ""
                prev = found.get(key)
                if prev is None or date <= prev.date:
                    found[key] = HistoryHit(commit, date, path, lineno, kind, shown)
            lineno += 1
        elif raw.startswith(" ") and path:
            lineno += 1
    return sorted(found.values(), key=lambda h: (h.date, h.path, h.line, h.kind))


def history_status(date: str) -> str:
    return "probably already public" if date <= CUTOFF_DATE else "primary Gitea only"


def tree_row(entries, hit: Hit) -> str:
    reason = allow_reason(entries, hit)
    action = "replaced" if reason is None else f"allowlisted: {reason}"
    return f"| tree | - | - | {hit.path} | {hit.line} | {hit.kind} | current | {action} |"


def history_row(h: HistoryHit) -> str:
    action = "rotate" if h.kind == "secret" else "history only"
    kind = h.kind + (f" ({h.shown})" if h.shown else "")
    return (
        f"| history | {h.commit[:10]} | {h.date} | {h.path} | {h.line} | {kind} | "
        f"{history_status(h.date)} | {action} |"
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--history", action="store_true")
    ap.add_argument("--markdown", action="store_true")
    args = ap.parse_args(argv)
    patterns = build_patterns(ROOT)
    if args.history:
        rows = scan_history(ROOT, patterns)
        for h in rows:
            print(
                history_row(h)
                if args.markdown
                else f"{h.path}:{h.line}:{h.kind} {h.commit[:10]} {h.date}"
                + (f" {h.shown}" if h.shown else "")
            )
        return 0
    entries = load_allowlist(ROOT)
    hits = scan_tree(ROOT, patterns)
    for h in hits:
        print(tree_row(entries, h) if args.markdown else f"{h.path}:{h.line}:{h.kind}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
