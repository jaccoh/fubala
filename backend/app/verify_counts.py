"""Pytest counts parsed from a verify output, so the coordinator can trust a
verify result as numbers instead of an exit code alone."""

from __future__ import annotations

import re
from collections.abc import Callable

from .guardrails import redact_secrets, strip_ansi

_WORDS = (
    "passed|failed|skipped|errors?|xfailed|xpassed|deselected|warnings?|reruns?"
)
_ITEM = rf"\d+ (?:{_WORDS})"
# a real pytest final line: optional `=` fences, "<n> <word>" items, " in <float>s"
_SUMMARY = re.compile(
    rf"^\s*(?:=+\s*)?(?P<items>{_ITEM}(?:, {_ITEM})*) in \d+(?:\.\d+)?s"
    r"(?: \(\d+:\d{2}:\d{2}\))?(?:\s*=*)?\s*$"
)
_KEYS = {
    "passed": "passed",
    "failed": "failed",
    "skipped": "skipped",
    "error": "errors",
    "errors": "errors",
    "xfailed": "xfailed",
    "xpassed": "xpassed",
    "deselected": "deselected",
    "warning": "warnings",
    "warnings": "warnings",
    "rerun": "reruns",
    "reruns": "reruns",
}
_RAN = ("passed", "failed", "errors", "skipped", "xfailed", "xpassed")

KEEP_HEAD = 1500
KEEP_TAIL = 2500
MAX_UNCUT = KEEP_HEAD + KEEP_TAIL


def _summary_lines(output: str) -> list[tuple[int, str, dict[str, int]]]:
    """(offset in the ANSI-stripped text, line, counts) per real summary line."""
    found = []
    pos = 0
    for line in strip_ansi(output).splitlines(keepends=True):
        m = _SUMMARY.match(line.rstrip("\r\n"))
        if m:
            counts: dict[str, int] = {}
            for item in m.group("items").split(", "):
                n, word = item.split(" ", 1)
                key = _KEYS[word]
                counts[key] = counts.get(key, 0) + int(n)
            found.append((pos, line.strip(), counts))
        pos += len(line)
    return found


def parse_summaries(output: str) -> dict | None:
    """{"lanes": [...], "totals": {...}, "ran": int}, one lane per summary
    line in order; None when the output has no pytest final line."""
    lanes = [c for _, _, c in _summary_lines(output)]
    if not lanes:
        return None
    totals: dict[str, int] = {}
    for lane in lanes:
        for k, v in lane.items():
            totals[k] = totals.get(k, 0) + v
    return {
        "lanes": lanes,
        "totals": totals,
        "ran": sum(totals.get(k, 0) for k in _RAN),
    }


_NOISE_PREFIX = ("Downloading ", "Downloaded ", "Building ", "Built ")
_NOISE_INSTALLED = re.compile(r"^Installed \d+ packages?\b")
MIN_TAIL = 500
MAX_FAILED_LINES = 200
MAX_E_RUNS = 5
MAX_E_RUN_LINES = 20
MAX_LINE = 300
PRIORITY_MARKER = "\n... [kept failures and summaries] ...\n"
MAX_FAILED_TESTS = 50
# one space after the word: captured log lines ("ERROR    root:x.py:5 msg") pad it
_FAILED_ID = re.compile(
    r"^(?:FAILED|ERROR) (?P<id>[^\s:]+::.+?|[^\s:]+\.py)(?: - |\s*$)"
)


def _drop_noise(text: str) -> str:
    keep = []
    for line in text.splitlines(keepends=True):
        s = line.strip()
        if s.startswith(_NOISE_PREFIX) or _NOISE_INSTALLED.match(s):
            continue
        keep.append(line)
    return "".join(keep)


def _head_tail(text: str, head_n: int, tail_n: int) -> str:
    head, tail = text[:head_n], text[-tail_n:]
    tail_start = len(text) - tail_n
    middle = [
        line
        for pos, line, _ in _summary_lines(text)
        if head_n <= pos < tail_start
    ]
    omitted = max(tail_start - head_n, 0)
    parts = [head, f"\n... [{omitted} chars omitted] ...\n"]
    if middle:
        parts.append("\n".join(middle) + "\n... [end of kept summary lines] ...\n")
    parts.append(tail)
    return "".join(parts)


def _priority_lines(text: str) -> list[str]:
    """Per lane (closed by a summary line, trailing text is its own lane):
    FAILED/ERROR lines, the first assertion blocks, then the count line."""
    ends = {pos: line for pos, line, _ in _summary_lines(text)}
    lanes: list[tuple[list[str], str | None]] = [([], None)]
    pos = 0
    for raw in text.splitlines(keepends=True):
        if pos in ends:
            lanes[-1] = (lanes[-1][0], ends[pos])
            lanes.append(([], None))
        else:
            lanes[-1][0].append(raw.rstrip("\r\n"))
        pos += len(raw)
    out: list[str] = []
    for lines, count in lanes:
        failed = [
            ln[:MAX_LINE]
            for ln in lines
            if ln.startswith(("FAILED ", "ERROR "))
        ][:MAX_FAILED_LINES]
        blocks: list[list[str]] = []
        prev_e = False
        for ln in lines:
            is_e = ln.startswith("E   ")
            if is_e and not prev_e:
                blocks.append([])
            if is_e and len(blocks) <= MAX_E_RUNS and len(blocks[-1]) < MAX_E_RUN_LINES:
                blocks[-1].append(ln[:MAX_LINE])
            prev_e = is_e
        out += failed
        for block in blocks[:MAX_E_RUNS]:
            out += block
        if count:
            out.append(count)
    return out


def trim_output(output: str, cap: int = MAX_UNCUT) -> str:
    """Shorten a long output to about `cap` chars. Output up to `cap` is
    returned as is. Otherwise package-manager noise goes first; a run with
    FAILED/ERROR/assertion lines keeps them (and each lane's count line)
    between a head and a tail, any other run is head + tail plus the summary
    lines that fall in the omitted middle.

    The output is at most `cap` whenever the FAILED/ERROR block fits in
    `cap`: head, tail and both markers shrink, down to nothing, to make room.
    Only a block longer than `cap` keeps the whole block plus a MIN_TAIL tail
    and exceeds `cap`, because failures are never dropped."""
    if len(output) <= cap:
        return output
    text = _drop_noise(strip_ansi(output))
    if len(text) <= cap:
        return text
    lines = text.splitlines()
    if not any(ln.startswith(("FAILED ", "ERROR ", "E   ")) for ln in lines):
        return _head_tail(text, cap * 3 // 8, cap - cap * 3 // 8)
    priority = _priority_lines(text)
    block_len = sum(len(ln) + 1 for ln in priority)
    omit_len = len(f"\n... [{len(text)} chars omitted] ...\n")
    budget = cap - block_len - len(PRIORITY_MARKER) - omit_len
    if block_len > cap:
        head_n, tail_n = 0, MIN_TAIL
    elif budget >= 0:
        tail_n = min(max(MIN_TAIL, budget * 5 // 8), budget)
        head_n = budget - tail_n
    else:
        head_n = tail_n = 0
    head = text[:head_n]
    tail = text[-tail_n:] if tail_n else ""
    seen = set(head.splitlines()) | set(tail.splitlines())
    block = [ln for ln in priority if ln not in seen]
    omitted = max(len(text) - len(head) - len(tail), 0)
    marker = f"\n... [{omitted} chars omitted] ...\n"
    body = "\n".join(block) + "\n" if block else ""
    if block_len <= cap and budget < 0:
        # no room for context: drop the omitted marker, then the priority marker
        room = cap - len(body)
        pri = PRIORITY_MARKER if block and len(PRIORITY_MARKER) <= room else ""
        room -= len(pri)
        return (marker if len(marker) <= room else "") + pri + body
    parts = [head, marker]
    if block:
        parts.append(PRIORITY_MARKER + body)
    parts.append(tail)
    return "".join(parts)


def failed_tests(
    output: str, redact: Callable[[str], str] = redact_secrets
) -> tuple[list[str], int]:
    """(failing pytest ids in first-seen order, count left out by the cap).
    Each id is redacted before it is cut, so a cut never splits a secret."""
    seen: dict[str, None] = {}
    for line in strip_ansi(output).splitlines():
        m = _FAILED_ID.match(line)
        if m:
            seen.setdefault(m.group("id"))
    ids = [redact(i)[:MAX_LINE] for i in seen]
    return ids[:MAX_FAILED_TESTS], max(len(ids) - MAX_FAILED_TESTS, 0)


def failed_tests_block(ids: list[str], omitted: int) -> str:
    """The prompt section naming the failing tests; "" when there are none."""
    if not ids:
        return ""
    lines = [f"## Failing tests ({len(ids) + omitted})", *ids]
    if omitted:
        lines.append(f"... and {omitted} more")
    return "\n".join(lines)


def count_mismatch(rc: int, counts: dict | None) -> str | None:
    """Why an exit-0 verify must still count as failed, or None."""
    if rc != 0 or not counts:
        return None
    totals = counts.get("totals") or {}
    failed, errors = totals.get("failed", 0), totals.get("errors", 0)
    if failed + errors <= 0:
        return None
    bits = []
    if failed:
        bits.append(f"{failed} failed")
    if errors:
        bits.append(f"{errors} errors")
    return "exit 0 but " + ", ".join(bits)
