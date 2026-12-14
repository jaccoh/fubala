"""Fail fast: a spec or coder session may end the run on purpose.

One signal for every execution path (pump, local CLI, pod CLI): a block at the
very end of the final text. Headless sessions have no Fubala tools, so a text
block is the only thing all paths can emit and one parser can read.

    FUBALA_FAIL
    reason: <one line>
    missing: <one line>
    unblock: <one line>
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime

FAIL_MARKER = "FUBALA_FAIL"
NOT_STATED = "(not stated)"
# optional field of the block: `fubala_wait: <ISO date> reason: <line>`
WAIT_MAX_DAYS = 120

# the headless RUN_TESTS_MARKER (headless.py); a literal here, headless imports us
_RUN_TESTS_MARKER = "FUBALA_RUN_TESTS"

FIRST_PASS_RULE = "- First pass, before any deep work: list the story's preconditions (inputs, files, owner decisions, other stories' code it relies on) and check each with at most a few reads or greps; if one is missing, fail at once."  # noqa: E501

# the prompt text is one bullet per line on purpose
FAIL_FAST_RULES = f"""\
Fail fast:
{FIRST_PASS_RULE}
- A failure is information: the story gets fixed (respec, reject reason, coordinator input) and runs again. Guessing wastes tokens and gets rejected anyway.
- Fail when the instructions are unclear or contradict each other.
- Fail when a required input is unreachable (file, design row, tool, credential).
- Fail when the change would leave the story's scope.
- Fail when you go in circles (the same error twice, a fix that does not converge).
- Do not fail on anything the repo itself settles: read it and decide.
- To fail, end your final text with these lines and nothing after them:
{FAIL_MARKER}
reason: <one line>
missing: <one line>
unblock: <one line>"""  # noqa: E501

_FIELD = re.compile(r"^([A-Za-z_]+)\s*:\s*(.*)$")


@dataclass(frozen=True)
class DeliberateFail:
    reason: str
    missing: str
    unblock: str
    # (end date in UTC, reason) from the optional fubala_wait field
    wait: tuple[datetime, str] | None = None
    # why a fubala_wait field was malformed (the runner adds its own reasons)
    wait_ignored: str | None = None

    def summary(self) -> str:
        return (
            f"deliberate: {self.reason} | missing: {self.missing} "
            f"| unblock: {self.unblock}"
        )


def _parse_wait(value: str | None) -> tuple[tuple[datetime, str] | None, str | None]:
    """`<ISO date> reason: <line>` -> ((until, reason), None); malformed ->
    (None, why); absent -> (None, None)."""
    if not value:
        return None, None
    head, sep, reason = value.partition("reason:")
    reason = reason.strip()
    if not sep or not reason:
        return None, "expected '<ISO date> reason: <line>'"
    try:
        until = datetime.fromisoformat(head.strip())
    except ValueError:
        return None, f"not an ISO date: {head.strip()!r}"
    if until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    return (until.astimezone(UTC), reason), None


def with_fail_rules(prompt: str) -> str:
    """Append FAIL_FAST_RULES unless the prompt already carries them (a
    per-app prompt override stored in the DB would otherwise skip them)."""
    if FAIL_FAST_RULES in prompt:
        return prompt
    return prompt.rstrip("\n") + "\n\n" + FAIL_FAST_RULES + "\n"


def parse_fail(text: str | None) -> DeliberateFail | None:
    """The fail block when the marker line is followed by nothing but
    `key: value` lines up to the end of `text`; else None. A mention of the
    marker anywhere earlier in the text never counts."""
    if not text:
        return None
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or lines[-1] == _RUN_TESTS_MARKER:
        return None
    start = None
    for i in range(len(lines) - 1, -1, -1):
        if lines[i] == FAIL_MARKER:
            start = i
            break
        if not _FIELD.match(lines[i]):
            return None
    if start is None:
        return None
    fields: dict[str, str] = {}
    for line in lines[start + 1 :]:
        m = _FIELD.match(line)
        if m:
            fields.setdefault(m.group(1).lower(), m.group(2).strip())
    wait, wait_ignored = _parse_wait(fields.get("fubala_wait"))
    return DeliberateFail(
        wait=wait,
        wait_ignored=wait_ignored,
        reason=fields.get("reason") or NOT_STATED,
        missing=fields.get("missing") or NOT_STATED,
        unblock=fields.get("unblock") or NOT_STATED,
    )
