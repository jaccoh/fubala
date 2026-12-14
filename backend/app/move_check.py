"""The mechanical move check: the detector only.

`detect` is pure: it pairs removed and added blocks of a unified diff that are
equal after normalising whitespace, and reports every other changed line. The
runner puts the result in the review ledger for `move_only` and `refactor`
stories. The per-project `review_methods` setting lives in `review_methods.py`.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field

from .changed_lines import HUNK, strip_diff_path

TRUNCATION_MARKER = "diff truncated at"
# a pure move of N lines costs about N extend steps: far above any reviewable diff, still fast
MAX_COMPARISONS = 200000

# (path, lineno, text, key); a sentinel entry is (None, 0, "", ("break", n))
Entry = tuple[str | None, int, str, str | tuple[str, int]]


@dataclass
class MoveResult:
    # (path, side "-" | "+", line number on that side, text)
    non_move: list[tuple[str, str, int, str]] = field(default_factory=list)
    moved_count: int = 0  # removed lines paired with an added line
    incomplete: bool = False
    over_budget: bool = False  # stopped at MAX_COMPARISONS; counts as incomplete


def changed_entries(diff_text: str) -> tuple[list[Entry], list[Entry]]:
    """The removed and the added lines as (path, lineno, text, key) entries.
    `key` is the normalised line; a unique sentinel entry separates two runs,
    so a block never spans them."""
    sides: dict[str, list[Entry]] = {"-": [], "+": []}
    paths = {"-": "", "+": ""}
    nums = {"-": 0, "+": 0}
    last: str | None = None  # the side of the previous hunk line
    in_hunk = False
    breaks = 0

    def close(side: str) -> None:
        nonlocal breaks
        if sides[side] and sides[side][-1][0] is not None:
            breaks += 1
            sides[side].append((None, 0, "", ("break", breaks)))

    for line in diff_text.splitlines():
        m = HUNK.match(line)
        if m:
            close("-"), close("+")
            nums["-"], nums["+"] = int(m.group(1)), int(m.group(2))
            in_hunk, last = True, None
            continue
        if in_hunk and line[:1] in ("-", "+"):
            side = line[0]
            if last not in (None, side) and side == "-":
                # a new removed run after an added run: both runs end
                close("-"), close("+")
            text = line[1:]
            sides[side].append((paths[side], nums[side], text, " ".join(text.split())))
            nums[side] += 1
            last = side
            continue
        if in_hunk and line.startswith("\\"):
            continue
        if in_hunk and (line == "" or line.startswith(" ")):
            close("-"), close("+")
            nums["-"] += 1
            nums["+"] += 1
            last = None
            continue
        in_hunk = False
        if line.startswith("diff --git "):
            _, _, rest = line.partition(" b/")
            paths["-"] = paths["+"] = rest
        elif line.startswith("--- ") and line[4:].strip() != "/dev/null":
            paths["-"] = strip_diff_path(line[4:])
        elif line.startswith("+++ ") and line[4:].strip() != "/dev/null":
            paths["+"] = strip_diff_path(line[4:])
    return sides["-"], sides["+"]


def detect(diff_text: str, min_block_lines: int) -> MoveResult:
    """Pair removed and added blocks that are equal after normalising
    whitespace (longest first, at least `min_block_lines` lines, every line
    used at most once) and report every other non-blank changed line."""
    removed, added = changed_entries(diff_text or "")
    index: dict[str | tuple[str, int], list[int]] = {}
    for j, entry in enumerate(added):
        index.setdefault(entry[3], []).append(j)
    # every maximal common block, longest first: (-length, i, j)
    heap: list[tuple[int, int, int]] = []
    steps = 0
    for i, entry in enumerate(removed):
        for j in index.get(entry[3], ()):
            if i and j and removed[i - 1][3] == added[j - 1][3]:
                continue  # not the start of a block
            n = 1
            while (
                i + n < len(removed)
                and j + n < len(added)
                and removed[i + n][3] == added[j + n][3]
            ):
                n += 1
                steps += 1
                if steps > MAX_COMPARISONS:
                    return MoveResult(incomplete=True, over_budget=True)
            if n >= min_block_lines:
                heap.append((-n, i, j))
    heapq.heapify(heap)
    used_r = [False] * len(removed)
    used_a = [False] * len(added)
    moved = 0
    while heap:
        neg, i, j = heapq.heappop(heap)
        n = -neg
        free = [not (used_r[i + k] or used_a[j + k]) for k in range(n)]
        if all(free):
            for k in range(n):
                used_r[i + k] = used_a[j + k] = True
            moved += n
            continue
        # part of the block is taken: its still-free stretches compete again
        k = 0
        while k < n:
            if not free[k]:
                k += 1
                continue
            start = k
            while k < n and free[k]:
                k += 1
            if k - start >= min_block_lines:
                heapq.heappush(heap, (start - k, i + start, j + start))
    non_move = [
        (path, side, lineno, text)
        for side, entries, used in (("-", removed, used_r), ("+", added, used_a))
        for (path, lineno, text, key), taken in zip(entries, used, strict=True)
        if path is not None and not taken and key
    ]
    return MoveResult(
        non_move=non_move, moved_count=moved, incomplete=TRUNCATION_MARKER in (diff_text or "")
    )
