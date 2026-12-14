"""The changed-line map of a unified diff, shared by the review methods."""

from __future__ import annotations

import re

HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def strip_diff_path(raw: str) -> str:
    raw = raw.split("\t", 1)[0].strip()
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        raw = raw[1:-1]
    return raw[2:] if raw[:2] in ("a/", "b/") else raw


def changed_lines(diff_text: str) -> dict[str, set[int]]:
    """Each path with added lines, mapped to the numbers of those lines on the
    new side. Deleted files (`+++ /dev/null`) and files with removals only
    are left out; paths are parsed by `strip_diff_path`."""
    out: dict[str, set[int]] = {}
    path: str | None = None
    num = 0
    in_hunk = False
    for line in (diff_text or "").splitlines():
        m = HUNK.match(line)
        if m:
            num, in_hunk = int(m.group(2)), True
            continue
        if in_hunk and line.startswith("+"):
            if path:
                out.setdefault(path, set()).add(num)
            num += 1
            continue
        if in_hunk and line.startswith(("-", "\\")):
            continue
        if in_hunk and (line == "" or line.startswith(" ")):
            num += 1
            continue
        in_hunk = False
        if line.startswith("diff --git "):
            _, _, rest = line.partition(" b/")
            path = rest
        elif line.startswith("+++ "):
            path = None if line[4:].strip() == "/dev/null" else strip_diff_path(line[4:])
    return out
