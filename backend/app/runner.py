"""Server-side story scheduler and the spec + AI-review pipeline.

The runner owns queued -> in_progress -> ai_review -> human_review (or back
to queued when the AI reviewer rejects). Humans own queue/approve/reject; done
is terminal. The scheduler lives in the server (never the UI) so the board
works headless — the Auto-Claude lesson.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import glob
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, NamedTuple

from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import defer
from sqlmodel import Session, func, or_, select

from . import (
    changed_lines,
    code_graph,
    complexity_review,
    finish,
    forge_errors,
    gate_decisions,
    memory,
    memory_batch,
    memory_capture,
    memory_index,
    memory_pack,
    memory_repeats,
    memory_sources,
    move_check,
    pods,
    post_merge,
    prep_children,
    procs,
    promote,
    review_evidence,
    review_freeze,
    review_methods,
    review_trigger,
    schedules,
    unblock,
    wait_queue,
    workspaces,
)
from . import headless as headless_exec
from . import refs as story_refs
from .auth import with_actor_role
from .brief import epic_scope_prompt_block, scope_prompt_block, spec_prompt_block
from .config import get_settings
from .db import session_scope
from .events import bus
from .failfast import WAIT_MAX_DAYS, DeliberateFail, parse_fail, with_fail_rules
from .guardrails import ToolPolicy, redact_secrets
from .models import (
    CLOSED_EPIC_STATUSES,
    SCOPE_IN,
    SCOPE_VERDICTS,
    Epic,
    EpicProject,
    PostMergeRun,
    Project,
    ProjectDelivery,
    Provider,
    ProviderModel,
    Repo,
    Story,
    StoryChangeType,
    StoryEvent,
    StoryExecution,
    StoryGate,
    StoryKind,
    StoryNote,
    StoryPriority,
    StoryStatus,
    effective_execution,
    effective_tier,
    utcnow,
)
from .providers import (
    Delta,
    GatewayError,
    OutputLimitError,
    ProviderGateway,
    StreamEvent,
    Usage,
)
from .providers.claude_code import READ_ONLY_CLI_TOOLS, is_cli_provider
from .registry import ProviderRegistry, UnknownModelError, limit_reset_zone
from .schemas import as_utc_iso
from .settings_store import (
    DEFAULTS,
    effective_prompt,
    get_provider_holds,
    load_settings,
    set_provider_holds,
)
from .target_branch import epic_targets, story_target_branch
from .verify_counts import (
    count_mismatch,
    failed_tests,
    failed_tests_block,
    parse_summaries,
    trim_output,
)


@dataclass(frozen=True)
class RejectFeedback:
    """One reject reason with its source, so prompts can label it."""

    reason: str
    source: str  # "operator" | "ai"


# most full-suite requests (FUBALA_RUN_TESTS) one headless round may make; a
# further one is treated as a finish (the pipeline's own verify follows)
HEADLESS_MAX_TEST_REQUESTS = 3
# the verify output tail handed back to the resumed session
HEADLESS_TEST_RESULT_CAP = 8 * 1024


class _HeadlessRequeued(Exception):
    """Internal control flow: the headless child hit a rate limit and the
    story was already requeued with backoff. The CODE stage must stop here
    without taking any failure path — the retry will start a fresh round."""


class _LimitRequeued(_HeadlessRequeued):
    """Internal control flow: requeued because the provider is limited. The
    code stage also undoes its own branch moves of this attempt."""


# start of every "no worker pod" wait note
POD_WAIT_PREFIX = "waiting for a worker pod"
# a conflict round that waits for a pod is picked up again after this long
CONFLICT_ROUND_POD_RETRY_S = 60.0


def _pod_wait_key(note: str) -> str:
    """A wait note's cause without its variable part (exception text, quota
    numbers): a repeated wait is judged by this, not by the whole text."""
    cause = note.removeprefix(f"{POD_WAIT_PREFIX}: ").removeprefix("waiting: ")
    return re.split(r"[:(]", cause, maxsplit=1)[0].strip()


class _ConflictRoundHeld(Exception):
    """Internal control flow: the conflict round's coder hit a probable Max
    limit and the provider is held. The round stays pending (no park); the
    pickup retries it after the hold."""


class _HeadlessAborted(_HeadlessRequeued):
    """Internal control flow: the worker pod was lost mid-run and the story
    was already dealt with: failed as infrastructure, or (the first loss only,
    see POD_LOST_REQUEUE_CAP) requeued, or left to the cancel endpoint that
    closed the pod. Caught wherever a requeue is, so the CODE stage stops
    without taking any further path."""


class _DeliberateFailStop(_HeadlessRequeued):
    """Internal control flow: the session ended the run on purpose (a
    FUBALA_FAIL block) and the story was already failed as "deliberate".
    Caught wherever a requeue is, so nothing further runs for this attempt."""


class _ReviewPodGone(Exception):
    """Internal control flow: the code review's worker pod was unavailable a
    second time. The review ends `incomplete`; nothing runs locally."""


def is_placeholder_line(line: str) -> bool:
    """True for the '[System: …]' provider placeholder lines. One predicate
    shared by `_meaningful` and `strip_placeholders` so the two can never
    drift apart."""
    return line.strip().startswith("[" + "System:")


def _meaningful(text: str) -> bool:
    """z.ai's anthropic endpoint emits literal '[System: …]' placeholder
    text for thinking-only turns; placeholder-only output is silence."""
    return any(line.strip() and not is_placeholder_line(line) for line in text.splitlines())


def strip_placeholders(text: str | None) -> str:
    """Drop provider placeholder lines ('[System: …]') from a deliverable.

    Blank lines survive so the shape of the text is preserved; callers
    needing emptiness semantics compare against ``strip()`` afterwards (see
    _spec_preflight).

    Round-trip safe: an already-clean text comes back byte-for-byte
    identical, trailing newline included ('x\\n' -> 'x\\n', not 'x'), so
    storing a deliverable never mutates it (pinned by test_spec_preflight).
    """
    if not text:
        return ""
    if not any(is_placeholder_line(line) for line in text.splitlines()):
        return text
    kept = [line for line in text.splitlines() if not is_placeholder_line(line)]
    # a trailing newline survives the strip, so a clean tail is not mutated
    return "\n".join(kept) + ("\n" if text.endswith("\n") else "")


def _has_spec(story: Story) -> bool:
    return bool((story.spec or "").strip())


def _routes_to_coder(story: Story, status: str) -> bool:
    """The scheduler's routing predicate: a story goes to the coder when it
    has a worktree base AND a spec, or when it already sits in executing.
    A story without a spec never enters executing from queued."""
    return (story.base_ref is not None and _has_spec(story)) or status == StoryStatus.EXECUTING


@dataclass
class AgentResult:
    text: str
    usage: Usage | None
    rounds: int
    tool_calls: int
    # False when the phase never produced a real answer (thinking-only or
    # output-capped turn): callers must NOT treat `text` as a deliverable.
    complete: bool = True
    # prompt + completion tokens of the call
    tokens: int = 0


@dataclass
class _ReviewTurn:
    """One code-review model session: its text and how it ended."""

    text: str = ""
    timed_out: bool = False
    turn_cap: bool = False


def _test_path_prompt(wrong: list[review_evidence.TestPath]) -> str:
    """The correction turn for MUTATIONS test paths that name no single file."""
    return "\n".join(
        [
            "=== CODE REVIEW TEST PATHS ===",
            "These `tests` paths in your MUTATIONS block are wrong:",
            *(
                f"- {t.old}: "
                + (
                    f"matches several files: {', '.join(t.candidates)}"
                    if t.candidates
                    else "no file matches"
                )
                for t in wrong
            ),
            "Reply with the full MUTATIONS block again, with every `tests` path "
            "starting at the repository root. No verdict yet.",
        ]
    )


class _FixRoundParked(Exception):
    """Internal control flow: a headless verify fix round crashed and the
    story was already parked in human_review. The caller must not finish it."""


class _TurnCapHit(workspaces.WorkspaceError):
    """A headless code round stopped on the --max-turns cap. The first coder
    round catches it and verifies the branch; anywhere else it fails the
    story through the plain WorkspaceError path with the same message."""

TURN_CAP_NOTE = "coder hit the turn cap; work may be incomplete"


log = logging.getLogger(__name__)

# A worker pod lost mid-run requeues its story this many times (per story,
# for its whole life) before the loss fails it as infrastructure.
POD_LOST_REQUEUE_CAP = 1
# the code review's worker pod unavailable: requeue once, then `incomplete`
REVIEW_POD_REQUEUE_CAP = 1
# short fixed wait of a run bounced by the backend-node fallback cap (a
# capacity wait, not a provider error)
FALLBACK_WAIT_SECONDS = 60
# a slot waiter older than this goes before every urgent/weight rule, except
# that in the test pool urgent waiters and aged normal ones share the grants
SLOT_WAIT_LIMIT_S = 3600.0
# how often short runs may take a slot ahead of one waiting full run
SHORT_OVERTAKES_MAX = 2
# test pool: one in this many contested grants goes to an aged normal waiter
AGED_NORMAL_EVERY = 4
# a story parked for pod room looks again after this long while that costs at
# most one read (quota full, or another story is ahead)
POD_ROOM_POLL_S = 10
# a worker pod that waits this long for a test slot is given back
POD_RETURN_WAIT_S = 1800.0
# start of story.error of a story the test queue holds back
_TEST_QUEUE_PREFIX = "waits: "

BILLING_MARKERS = (
    "credit balance",
    "billing",
    "insufficient_quota",
    "insufficient balance",
    "payment required",
)

RATE_LIMIT_MARKERS = ("rate_limit", "ratelimit", "rate limit", "1302")

# retention sweep: first run after start(), then daily (see app/retention.py)
RETENTION_FIRST_DELAY = 600.0
RETENTION_INTERVAL = 86400.0

# Minimum spacing between land-poll sweeps against Gitea. The scheduler tick
# (story_poll_interval) can be seconds in dev/tests while a real Gitea would
# rather not be hammered: one sweep per tick, but never more often than this.
# Overridable (tests) via the FUBALA_LAND_POLL_MIN_INTERVAL env var.
LAND_POLL_MIN_INTERVAL = float(
    os.environ.get("FUBALA_LAND_POLL_MIN_INTERVAL", "15.0")
)

# Wall-clock caps for the Gitea/git sweeps that run off the event loop. Their
# sum (480 s) stays under SCHEDULER_LIVE_STALL_GRACE_SECONDS (600 s), so a long
# tick can never trip /health/live. A capped sweep is retried on a later tick.
LAND_SWEEP_CAP = 90.0
RECONCILE_SWEEP_CAP = 90.0
PUSH_SWEEP_INTERVAL = 120.0
TRAIN_SWEEP_CAP = 300.0
REVIEW_SWEEP_CAP = 90.0
MEMORY_SWEEP_CAP = 30.0
# pause after the memory index has caught up
MEMORY_IDLE_WAIT = 30.0
# how often every fact is compared with its source, git included
MEMORY_SOURCES_INTERVAL = 3600.0

# land_state marker for "mergeable was False, first seen at <timestamp>" —
# a conflict is only declared after TWO consecutive False observations that
# are also far enough apart in wall-clock time, because Gitea computes
# mergeable asynchronously. Counting polls alone is not enough: with a fast
# tick (tests, dev) two polls can land 100ms apart and "two consecutive"
# degenerates into "one". The dwell below is only a FLOOR — in production
# LAND_POLL_MIN_INTERVAL spaces the sweeps 15s apart, so the dwell is
# satisfied by the second poll and the effective confirmation time stays
# "two consecutive polls" as specified. Overridable via the
# FUBALA_LAND_CONFLICT_MIN_DWELL env var (tests).
LAND_CONFLICT_MIN_DWELL = float(
    os.environ.get("FUBALA_LAND_CONFLICT_MIN_DWELL", "2.0")
)
_LAND_CONFLICT = "merge_conflict"

# Upper bound on the scheduler's locked-database backoff. The first locked
# tick waits one poll interval, every further consecutive one doubles up to
# this cap — the wait itself must never approach the stall bounds (/health's
# banner flag, /health/live's dead-loop verdict), or a merely contended DB
# would read as a dead scheduler.
SCHEDULER_LOCK_BACKOFF_CAP = 5.0


def _is_locked_db(exc: BaseException) -> bool:
    """True for a SQLAlchemy-wrapped SQLite 'database is locked' error — the
    contention signature the 26 Oct incident died on. The string test is on
    the rendered message because the driver's original error is nested."""
    return isinstance(exc, OperationalError) and "database is locked" in str(exc)

# ---- land race: main moved after a green suite --------------------------------
#
# The land job merges main into the PR branch, runs the suite on the merge
# result and only then merges via the API. When main moves between the green
# suite and the merge, Gitea refuses the merge and the land context fails on
# a sha that ALSO carries an earlier green test context. That pair — a failed
# land context plus a success whose description carries the marker below —
# is the race signature. It is invisible in the combined status (worst state
# wins) and in latest-per-context views: only the FULL status list carries
# the marker, which is why the recovery reads all_statuses, not
# combined_status.
LAND_RACE_MARKER = "suite green on the merge result"
LAND_CONTEXT_SUFFIX = "/ land (pull_request)"
# At most this many automatic branch updates per story; after that the story
# parks at the human gate exactly as a non-race failure does. A human action
# (approve/retry-land) legitimately clears the counter.
LAND_RACE_MAX_ATTEMPTS = 3
_LAND_RACE = "land_race"
# A PR-lane CI test-pod timeout reruns the land once before the story parks.
# land_state holds "land_infra:<n>:<head sha>:<ISO>".
_LAND_INFRA = "land_infra"
PR_LAND_INFRA_RETRY_CAP = 1

# ---- land green but unmerged: the merge was refused and the job went green --
#
# The land job posts its race-marker success status on the tested sha BEFORE
# the merge POST, so a refused merge (405/409) still leaves a sha whose
# combined status is exactly "success" while the PR stays open. The runner
# cannot see the failed job from the statuses alone, so it polls the PR
# itself: open + merged false + combined status "success" (the literal only --
# None/pending/failure never qualify, a story without CI wiring would
# otherwise re-land forever) after the dwell below means the story re-lands
# itself via update_branch, sharing the land-race attempt budget. A CI PR
# (any changed path under the forge's CI paths) is green-and-unmerged ON PURPOSE -- the
# land job exits 0 "waiting for coordinator" and a human merges it -- so
# those never re-land; they get one explanatory note instead.
LAND_GREEN_UNMERGED_MIN_DWELL = float(
    os.environ.get("FUBALA_LAND_GREEN_UNMERGED_MIN_DWELL", "1200.0")
)
_LAND_GREEN_UNMERGED = "land_green"
# Re-lands in one project run one at a time: the per-project land lock
# (projects.land_lock_*) is held from update_branch until the holder leaves
# `landing`. A holder older than this no longer counts, so a stuck one can
# never block its project.
LAND_LOCK_MAX_HOLD = float(os.environ.get("FUBALA_LAND_LOCK_MAX_HOLD", "3600.0"))
_LAND_POLICY_EXPIRED = "land_policy_expired"
_CI_PR_NOTE = "CI PR green, waiting for the coordinator's force-merge"
# A landing re-armed on a red head: "land_after:<json>" holds the head sha, the
# approve time and the newest status key of that head at that time (null when
# the forge cannot list statuses). Only a newer status judges the new landing.
_LAND_AFTER = "land_after:"


def _status_key(entry: dict) -> tuple[str, int]:
    """The order of pr.latest_context_states: update time, then id."""
    try:
        ident = int(entry.get("id") or 0)
    except (TypeError, ValueError):
        ident = 0
    return str(entry.get("updated_at") or entry.get("created_at") or ""), ident


def _land_after_stamp(head_sha: str, now: datetime, statuses: list | None) -> str:
    key = None if statuses is None else max(map(_status_key, statuses), default=("", 0))
    return _LAND_AFTER + json.dumps([head_sha, as_utc_iso(now), key])


def _land_after(land_state: str | None) -> tuple[str, datetime, tuple[str, int] | None] | None:
    """(head sha, approve time, newest old status key), or None for an
    absent/unparsable stamp."""
    if not land_state or not land_state.startswith(_LAND_AFTER):
        return None
    try:
        head_sha, stamp, key = json.loads(land_state[len(_LAND_AFTER) :])
        since = datetime.fromisoformat(stamp)
        if key is not None:
            key = (str(key[0]), int(key[1]))
    except (ValueError, TypeError, IndexError, KeyError):
        return None
    if since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    return str(head_sha), since, key


def _fresh_statuses(statuses: list, after: tuple[str, int]) -> list[dict]:
    """The latest entry of each context, where it is newer than `after`."""
    latest: dict[str, dict] = {}
    for entry in statuses:
        context = str(entry.get("context") or "default")
        if context not in latest or _status_key(entry) > _status_key(latest[context]):
            latest[context] = entry
    return [entry for entry in latest.values() if _status_key(entry) > after]


def _land_stamp_since(marker: str, land_state: str | None) -> datetime | None:
    """Parse a "<marker>:<ISO-8601 UTC>" dwell stamp out of land_state.

    Shared by _land_conflict_since and _land_green_unmerged_since. A bare or
    unparsable marker reads as None, restarting the dwell clock — a stamp can
    never manufacture a verdict on its own."""
    if not land_state or not land_state.startswith(marker):
        return None
    stamp = land_state[len(marker) :].lstrip(":")
    try:
        seen = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=UTC)  # SQLite round trips lose tzinfo
    return seen


def _land_race_attempts(land_state: str | None) -> int:
    """How many automatic land-race updates this story has already had.

    land_state holds "<_LAND_RACE>:<n>" (all state lives on the row so a
    restart resumes from the DB). Mirrors _land_conflict_since: a bare or
    unparsable marker reads as 0, never as a verdict on its own."""
    if not land_state or not land_state.startswith(_LAND_RACE):
        return 0
    # "<marker>:<n>" (legacy) or "<marker>:<n>:<stale sha>:<ISO>"
    raw = land_state[len(_LAND_RACE) :].lstrip(":").split(":", 1)[0]
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def _land_race_stamp(attempts: int, stale_sha: str, now: datetime) -> str:
    return f"{_LAND_RACE}:{attempts}:{stale_sha}:{as_utc_iso(now)}"


def _land_race_stale(land_state: str | None) -> tuple[str, datetime] | None:
    """The head sha the last branch update replaced, and when the update was
    made, or None for a legacy/absent stamp. A failed status on that sha is
    from before the update and never decides a re-land."""
    if not land_state or not land_state.startswith(_LAND_RACE):
        return None
    parts = land_state[len(_LAND_RACE) :].lstrip(":").split(":", 2)
    if len(parts) < 3 or not parts[1]:
        return None
    try:
        since = datetime.fromisoformat(parts[2])
    except ValueError:
        return None
    if since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    return parts[1], since


def _land_infra_attempts(land_state: str | None) -> int:
    """How many CI-timeout reruns this story has had (0 for no/bad stamp)."""
    if not land_state or not land_state.startswith(_LAND_INFRA):
        return 0
    raw = land_state[len(_LAND_INFRA) :].lstrip(":").split(":", 1)[0]
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def _land_infra_stamp(attempts: int, sha: str, now: datetime) -> str:
    return f"{_LAND_INFRA}:{attempts}:{sha}:{as_utc_iso(now)}"


def _land_infra_stale(land_state: str | None) -> tuple[str, datetime] | None:
    """The head sha the last CI rerun ran on and when it was requested, or
    None for an absent/unparsable stamp."""
    if not land_state or not land_state.startswith(_LAND_INFRA):
        return None
    parts = land_state[len(_LAND_INFRA) :].lstrip(":").split(":", 2)
    if len(parts) < 3 or not parts[1]:
        return None
    try:
        since = datetime.fromisoformat(parts[2])
    except ValueError:
        return None
    if since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    return parts[1], since


def _land_conflict_since(land_state: str | None) -> datetime | None:
    """When the current run of consecutive `mergeable: false` observations
    started, or None when land_state carries no conflict stamp.

    land_state holds "<_LAND_CONFLICT>:<ISO-8601 UTC timestamp>" (all state
    lives on the row so a restart resumes from the DB). A bare legacy marker
    without a timestamp reads as None, restarting the dwell clock — it can
    never manufacture a conflict on its own."""
    return _land_stamp_since(_LAND_CONFLICT, land_state)


def _land_green_unmerged_since(land_state: str | None) -> datetime | None:
    """When `green + unmerged` was first observed, or None without the stamp.

    land_state holds "<_LAND_GREEN_UNMERGED>:<ISO-8601 UTC timestamp>",
    mirroring _land_conflict_since so the dwell math is shared. The stamp is
    reset on every non-matching poll (merged/pending/failure/None): a stale
    stamp must never fire a re-land later."""
    if not land_state or not land_state.startswith(_LAND_GREEN_UNMERGED):
        return None
    rest = land_state[len(_LAND_GREEN_UNMERGED) :].lstrip(":")
    # the stamp carries the land-race attempts already spent
    # ("<marker>:<spent>:<ISO>"); the ISO tail is everything after the
    # FIRST colon (ISO timestamps themselves contain colons)
    stamp = rest.split(":", 1)[1] if ":" in rest else rest
    try:
        seen = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=UTC)  # SQLite round trips lose tzinfo
    return seen


def _land_green_unmerged_attempts(land_state: str | None) -> int:
    """Land-race attempts already spent, read from a green-unmerged stamp.

    The stamp keeps them ("<marker>:<spent>:<ISO>") because the re-lands it
    triggers share ONE land-race budget per story. Missing/unparsable is 0."""
    if not land_state or not land_state.startswith(_LAND_GREEN_UNMERGED):
        return 0
    rest = land_state[len(_LAND_GREEN_UNMERGED) :].lstrip(":")
    parts = rest.split(":")
    if len(parts) < 2:
        return 0
    try:
        return max(0, int(parts[0]))
    except ValueError:
        return 0


def _note_update_branch_unsupported(db: Session, story: Story, e: Exception) -> None:
    """One unsupported_op note per story, however many polls hit it."""
    for event in db.exec(
        select(StoryEvent).where(StoryEvent.story_id == story.id, StoryEvent.kind == "note")
    ).all():
        if '"unsupported_op"' in (event.data or "") and "update_branch" in (event.data or ""):
            break
    else:
        record_event(
            db,
            story.id,
            "note",
            {
                "unsupported_op": "update_branch",
                "reason": f"update_branch is not supported by this forge: {e}",
            },
        )
    story.updated_at = utcnow()
    db.add(story)
    db.commit()


def _local_merge_main(
    db: Session, story: Story, project: Project, token: str
) -> tuple[str, str, list[str]] | None:
    """Merge the base into the story branch in the story worktree and push it
    with the forge's push env. None when this project has no worktree to do it
    in (the caller keeps the unsupported_op note); WorkspaceError when git fails."""
    from .forge import forge_for

    if not project.root:
        return None
    try:
        workspaces.restore_worktree(project.root, story.id)
    except workspaces.WorkspaceError:
        return None
    primary = db.get(Repo, project.primary_repo_id) if project.primary_repo_id else None
    push_env = forge_for(project).push_env(project.pr_api_base or "", token) or None
    status, sha, conflicts = workspaces.merge_base_into_story(
        project.root,
        story.id,
        story_target_branch(db, story) or "main",
        primary,
        push_env,
        story.pushed_sha,
    )
    if status == "merged":
        # the merge commit was pushed to the story branch: keep pushed_sha the
        # remote tip so the next land push is not read as foreign commits
        story.pushed_sha = sha
    if status != "up_to_date":
        old = workspaces.parents(project.root, sha)[:1] if status == "merged" else []
        record_event(
            db,
            story.id,
            "note",
            {
                "local_merge_main": status,
                "sha": sha,
                **({"head_from": old[0]} if old else {}),
                **({"conflicts": conflicts} if conflicts else {}),
            },
        )
    return status, sha, conflicts


class LandParked(Exception):
    """A head guard parked the story (already HUMAN_REVIEW, published). Not a
    PullRequestError or WorkspaceError: no handler may overwrite the park."""

    def __init__(self, error: str) -> None:
        super().__init__(error)
        self.error = error


def _head_guard_note(e: workspaces.HeadGuardError) -> dict[str, Any]:
    return {"head_guard": True, "expected": e.expected, "actual": e.actual, "by": "fubala"}


def _land_local_merge(db: Session, story: Story, project: Project, token: str) -> str | None:
    """`_local_merge_main` for the land paths: its status, None when there is
    no worktree to merge in; a git failure becomes a PullRequestError, a head
    guard failure parks the story and raises LandParked."""
    try:
        res = _local_merge_main(db, story, project, token)
    except workspaces.HeadGuardError as e:
        prev = story.status
        story.status = StoryStatus.HUMAN_REVIEW
        story.error = e.error
        story.land_state = None
        record_event(db, story.id, "note", _head_guard_note(e))
        _landing_publish(
            db,
            story,
            prev,
            {
                "from": prev,
                "to": StoryStatus.HUMAN_REVIEW,
                "landing": True,
                "error": story.error,
            },
        )
        raise LandParked(e.error) from e
    except workspaces.WorkspaceError as e:
        raise forge_errors.PullRequestError(redact_secrets(str(e))) from e
    return res[0] if res else None


def _update_branch_or_local_merge(
    db: Session, story: Story, project: Project, token: str, *, local: bool = True
) -> str | None:
    """forge.update_branch; on ForgeUnsupported (and `local`) a local merge of
    the base. Returns "merged" or "conflict" for the local outcomes, None for an
    accepted update. Re-raises ForgeUnsupported when nothing local applies."""
    from .forge import ForgeUnsupported, forge_for

    try:
        forge_for(project).update_branch(
            project.pr_api_base, project.pr_repo, token, int(story.pr_index)
        )
    except ForgeUnsupported:
        status = _land_local_merge(db, story, project, token) if local else None
        if status in ("merged", "conflict"):
            return status
        raise
    return None


def _ci_pr_note_exists(db: Session, story_id: str) -> bool:
    """Has the one CI-PR note already been written for this story?

    The CI-paths note must be idempotent — exactly one per story no matter how
    many sweeps pass while the coordinator's merge is pending."""
    events = db.exec(
        select(StoryEvent).where(
            StoryEvent.story_id == story_id, StoryEvent.kind == "note"
        )
    ).all()
    for event in events:
        try:
            data = json.loads(event.data or "{}")
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("ci_pr_green"):
            return True
    return False

def _land_merge_outcome(
    db: Session,
    story: Story,
    project: Project,
    token: str,
    head_sha: str,
    info: dict,
    tag: dict,
    fast_merge: bool,
) -> dict | None:
    """Merge the PR pinned to head_sha and settle the story: DONE on success,
    the conflict gate on a conflict, human_review on any other refusal.
    Returns None when the poll is settled; the refusal note when the merge was
    refused because the PR is behind (the caller re-lands, skipping the dwell)."""
    from .forge import forge_for

    if not _may_merge(db, story, head_sha):
        return None
    try:
        forge_for(project).merge_pull(
            project.pr_api_base,
            project.pr_repo,
            token,
            int(story.pr_index),
            head_sha,
        )
    except forge_errors.PullRequestError as merge_err:
        flags = {
            "merge_refused": True,
            "http_status": merge_err.http_status,
            "body": merge_err.body,
        }
        refused_note = {
            "delivery": "push",
            **tag,
            **flags,
            "error": f"land failed: {merge_err}",
            "pr_index": story.pr_index,
            "pr_url": story.pr_url,
        }
        if _land_refused_behind(
            merge_err, project, token, head_sha, info, story_target_branch(db, story)
        ):
            # another story merged first: not a verdict. Re-land
            # (the refusal is the proof), skipping the dwell.
            return refused_note
        if _merge_conflict_verdict(merge_err, info):
            record_event(db, story.id, "note", refused_note)
            _land_conflict_gate(db, story, tag)
            return None
        prev = story.status
        story.status = StoryStatus.HUMAN_REVIEW
        story.error = refused_note["error"]
        story.land_state = None
        record_event(db, story.id, "note", refused_note)
        _landing_publish(
            db,
            story,
            prev,
            {
                "from": prev,
                "to": StoryStatus.HUMAN_REVIEW,
                "landing": True,
                "error": story.error,
                **tag,
                **flags,
                "pr_index": story.pr_index,
                "pr_url": story.pr_url,
            },
        )
        return None
    flags = {
        **tag,
        "merged": True,
        **({} if fast_merge else {"after_update": True}),
        "pr_index": story.pr_index,
        "pr_url": story.pr_url,
    }
    _finish_own_merge(db, project, token, story, head_sha, flags, {"delivery": "push", **flags})
    return None


def _park_landing(
    db: Session, story: Story, error: str, extra: dict | None = None
) -> None:
    """Park a landing story at the human gate with `error`, and publish."""
    prev = story.status
    story.status = StoryStatus.HUMAN_REVIEW
    story.error = error
    story.land_state = None
    _landing_publish(
        db,
        story,
        prev,
        {
            "from": prev,
            "to": StoryStatus.HUMAN_REVIEW,
            "landing": True,
            "error": story.error,
            **(extra or {}),
            "pr_index": story.pr_index,
            "pr_url": story.pr_url,
        },
    )


def _may_merge(db: Session, story: Story, head_sha: str) -> bool:
    """The check before Fubala's own merge call; parks on commits after the
    approval, waits when git cannot tell."""
    ok, bad = finish.check_commits(db, story, str(head_sha))
    finish.note_commit_check(db, story, ok, bad)
    if ok is False:
        error = (
            finish.extra_commits_error(bad) if story.approved_sha else finish.UNAPPROVED
        )
        _park_landing(db, story, error)
    return ok is True


def _finish_own_merge(
    db: Session,
    project: Project,
    token: str,
    story: Story,
    head_sha: str,
    extra: dict,
    note: dict,
) -> None:
    """Settle a story whose PR Fubala just merged. An unreadable PR leaves it
    landing: the next poll sees it merged."""
    from .forge import forge_for

    try:
        info = forge_for(project).get_pull(
            project.pr_api_base, project.pr_repo, token, int(story.pr_index)
        )
    except forge_errors.PullRequestError:
        return
    _finish_merged_pull(
        db, project, story, {**info, "head_sha": head_sha}, extra=extra, note=note
    )


_MERGE_PROOF = "merge_proof"


def _settle_unproven(db: Session, story: Story, proof: finish.Proof) -> None:
    """A merged PR without a proof, on a landing story: unknown changes
    nothing, a merge commit not visible yet dwells, anything else parks."""
    from . import train as train_module

    if proof.ok is None:
        finish.note_unknown(db, story, proof)
        return
    if proof.why == "missing":
        seen = _land_stamp_since(_MERGE_PROOF, story.land_state)
        now = utcnow()
        if seen is None or (now - seen).total_seconds() < train_module.LAND_MISSING_MIN_DWELL:
            if seen is None:
                story.land_state = f"{_MERGE_PROOF}:{as_utc_iso(now)}"
            story.updated_at = now
            db.add(story)
            db.commit()
            return
    finish.set_final(db, story, StoryStatus.DONE, proof=proof)  # merged=False
    _park_landing(db, story, proof.error)


def _land_waiting_note_exists(db: Session, story_id: str, head_sha: Any) -> bool:
    """Has the land_job=false "mergeable still unknown" note been written for
    this head sha? One per sha, however many polls see mergeable None."""
    events = db.exec(
        select(StoryEvent).where(
            StoryEvent.story_id == story_id, StoryEvent.kind == "note"
        )
    ).all()
    for event in events:
        try:
            data = json.loads(event.data or "{}")
        except ValueError:
            continue
        if (
            isinstance(data, dict)
            and data.get("land_waiting_mergeable")
            and data.get("head_sha") == head_sha
        ):
            return True
    return False


# Infrastructure failures: the provider/credential layer is broken (missing
# key, auth rejected, endpoint gone). Distinct from TRANSIENT_MARKERS (below):
# these do NOT requeue with backoff — the same model would fail identically
# forever. They fail the story with an "infrastructure: " prefix but KEEP
# story.model: an operator retry at stage=queued re-runs on the same model,
# and the scheduler replaces it only when the registry says it is unusable
# (never with a cheaper skill tier). Matched against the GatewayError string
# only, never against coder output, so the markers stay specific.
INFRA_MARKERS = (
    "missing credentials",
    "authenticationerror",
    "auth_error",
    "401",
    "403",
    "api key",
    "api_base",
    "connection error",
)

# The minimum a generated spec must contain before it may be handed to AI
# review (see prompts/spec_writer.md). Context/Risks may legitimately be thin;
# these three may not. Case-insensitive: models write headings both ways.
REQUIRED_SPEC_SECTIONS = ("## Goal", "## Implementation steps", "## Acceptance checks")


def _missing_spec_section(text: str | None) -> str | None:
    """The first mandatory spec section heading missing from `text`, or None.

    Case-insensitive (models write headings both ways) and substring-based,
    exactly like the section check the spec phase already runs
    (test_deliverable_guard.py pins the helper's behaviour).
    """
    if not text or not text.strip():
        return REQUIRED_SPEC_SECTIONS[0]
    lowered = text.lower()
    for section in REQUIRED_SPEC_SECTIONS:
        if section.lower() not in lowered:
            return section
    return None


def _spec_sections_ok(text: str | None) -> bool:
    """True when the text carries every mandatory spec section."""
    return _missing_spec_section(text) is None


def _deliverable_ok(text: str | None, kind: str) -> bool:
    """The spec phase's deliverable check. Code stories need the mandatory
    sections; an info deliverable (the finished document) or a prep one only
    needs to be non-empty."""
    if kind == StoryKind.CODE:
        return _spec_sections_ok(text)
    return bool(text and text.strip())


_TIER_LINE_RE = re.compile(r"^[ \t]*FUBALA_TIER:.*(?:\n|$)", re.MULTILINE)
_TIER_PARSE_RE = re.compile(
    r"^[ \t]*FUBALA_TIER:[ \t]*([123])"
    r"(?:[ \t]+outside:[ \t]*(.*?))?"
    r"(?:[ \t]+owner_rule:[ \t]*(.*?))?"
    r"[ \t]+reason:[ \t]*(\S.*?)[ \t]*$",
    re.MULTILINE,
)
_TIER_SCOPE_SOURCES = ("project scope", "epic scope", "brief")


class _TierLine(NamedTuple):
    tier: int
    outside: str
    owner_rule: str
    reason: str
    stripped: str


def _cites_owner_rule(reason: str | None) -> bool:
    """Heuristic: the filer's tier reason quotes an owner rule."""
    return "owner" in (reason or "").lower()


def _tier_claim_block(story: Story, epic: Epic | None = None) -> str:
    epic_lines = []
    if epic is not None:
        closed = epic.status in CLOSED_EPIC_STATUSES
        epic_lines = [
            f"Epic: {epic.title} (status {epic.status}, {'closed' if closed else 'open'}). "
            "A story in a closed epic (done or archived) is at least tier 2."
        ]
    owner_lines = []
    if _cites_owner_rule(story.tier_reason):
        owner_lines = [
            f"The filer's tier reason cites an owner rule: {story.tier_reason}",
            "Any raise must fill `owner_rule:` with why that owner rule does not hold "
            "for this story; a raise without it is not applied.",
        ]
    return "\n".join(
        [
            "## Tier claim",
            f"This story claims tier {story.tier or 1}: {story.tier_reason or 'not stated'}",
            *epic_lines,
            "The tier is about scope only:",
            "- 1 = inside a subject already discussed;",
            "- 2 = fits the project goal but is new;",
            "- 3 = a new direction outside the project scope's boundaries.",
            "Size, risk, file count and whether control paths are touched are never "
            "tier criteria.",
            "Check the claim against both the project scope and the epic scope above "
            "(and the paths the work touches). Emit exactly one line before `## Goal`:",
            "FUBALA_TIER: <1|2|3> [outside: <source>] [owner_rule: <why it does not hold>] "
            "reason: <one line>",
            "The optional fields come in this order. A raise must fill `outside:` with the "
            "source you checked: `project scope`, `epic scope` or `brief`, plus the section "
            "or boundary the story falls outside of; a raise without it is not applied.",
            *owner_lines,
            "Your assessed tier is only used to raise a mis-tiered story; it never lowers one.",
        ]
    )


def _parse_tier_line(text: str) -> _TierLine | None:
    """The parsed tier line plus the text without it; None when the line is
    missing or malformed. Every FUBALA_TIER line is stripped from the
    returned text."""
    lines = _TIER_LINE_RE.findall(text or "")
    if not lines:
        return None
    match = _TIER_PARSE_RE.match(lines[0].strip())
    if match is None:
        return None
    return _TierLine(
        int(match.group(1)),
        (match.group(2) or "").strip(),
        (match.group(3) or "").strip(),
        match.group(4),
        _TIER_LINE_RE.sub("", text),
    )


_BUDGET_LINE_RE = re.compile(r"^[ \t]*FUBALA_BUDGET:.*(?:\n|$)", re.MULTILINE)
_BUDGET_PARSE_RE = re.compile(r"^FUBALA_BUDGET:[ \t]*(\d+)[ \t]+reason:[ \t]*(\S.*?)[ \t]*$")
_BUDGET_MIN, _BUDGET_MAX = 1, 160
_BUDGET_PROPOSAL_BLOCK = "\n".join(
    [
        "## Coder tool budget",
        "For a large move or split (many files or many tests to move) you may emit "
        "one line before `## Goal`:",
        f"FUBALA_BUDGET: <{_BUDGET_MIN}..{_BUDGET_MAX}> reason: <one line>",
        "Omit it otherwise; the app default applies.",
    ]
)


def _parse_budget_line(text: str) -> tuple[int | None, str, str]:
    """(value, reason, text without the line). value is None when there is no
    line, or when it is malformed or outside 1..160; then `reason` holds the
    rejected line ("" when there is none). Every FUBALA_BUDGET line is
    stripped from the returned text."""
    lines = _BUDGET_LINE_RE.findall(text or "")
    stripped = _BUDGET_LINE_RE.sub("", text or "")
    if not lines:
        return None, "", stripped
    line = lines[0].strip()
    match = _BUDGET_PARSE_RE.match(line)
    if match is None or not _BUDGET_MIN <= int(match.group(1)) <= _BUDGET_MAX:
        return None, line, stripped
    return int(match.group(1)), match.group(2), stripped


def _apply_spec_budget(db: Session, story: Story, explicit: int | None, by: str | None) -> None:
    """The spec-gate approve's budget, shared by the human approve and the
    auto gate. An explicit value wins; else a spec proposal fills an empty
    budget only. Never call it at the code gate (base_ref set)."""
    if explicit is not None:
        previous = story.max_tool_calls
        story.max_tool_calls = explicit
        record_event(
            db,
            story.id,
            "note",
            {"max_tool_calls": True, "from": previous, "to": explicit, "gate": "spec", "by": by},
        )
        return
    proposal = story.proposed_max_tool_calls
    if proposal is None:
        return
    if story.max_tool_calls is not None:
        record_event(
            db,
            story.id,
            "note",
            {"source": "spec proposal", "applied": False, "reason": "budget already set"},
        )
        return
    story.max_tool_calls = proposal
    record_event(
        db,
        story.id,
        "note",
        {
            "max_tool_calls": True,
            "from": None,
            "to": proposal,
            "source": "spec proposal",
            "reason": story.proposed_max_tool_calls_reason,
        },
    )


def _stamp_brief_version(spec: str, version: int | None) -> str:
    """Make sure a spec written with the project brief records `brief vN`.

    Done in code because a cheap spec writer may drop the instruction. The
    appended line ends with a period: a bare `brief vN` last line would read
    as a truncated spec to the preflight's terminal-line rule."""
    if version is None:
        return spec
    if re.search(rf"\bbrief v{version}\b", spec or "", re.IGNORECASE):
        return spec
    return (spec or "").rstrip() + f"\n\nbrief v{version}.\n"


# ---- deterministic spec preflight (the AI-review gate's local half) -------
#
# Everything below runs before any LLM call: an incomplete, truncated or
# placeholder-only spec must never cost a review round. Kind-aware exactly
# like _deliverable_ok: only code stories owe the mandatory sections.

# characters a complete final line may end with: sentence-final punctuation,
# closing brackets/quotes, and a table row's closing pipe
_TERMINAL_CHARS = tuple(".!?…:;)]}\"'”’|")
_LIST_ITEM_RE = re.compile(r"^(?:[-*+]\s|\d+[.)]\s)")


def _line_is_terminal(raw: str) -> bool:
    """True when a line may legitimately be the last one of a document:
    sentence-final punctuation, a list item/checkbox, or an indented
    continuation (a sub-bullet or a wrapped numbered item)."""
    stripped = raw.strip()
    if not stripped:
        return False
    if raw[:1].isspace():
        return True
    if _LIST_ITEM_RE.match(stripped):
        return True
    return stripped[-1] in _TERMINAL_CHARS


def _truncated_spec(text: str) -> bool:
    """Clear truncation signals only — false rejections burn requeue cycles:
    an odd number of ``` fence lines (an unclosed fence), or a last line that
    is none of the acceptable terminal forms (a bare trailing heading is
    mid-document by definition).

    Backticks are never counted across the whole text: they are only markup
    when they sit on their own fence lines, so an odd number of inline
    backticks is NOT a truncation signal on its own — a lone ` inside a fence
    or in prose with a terminal last line is a complete spec. Odd ∧
    non-terminal is already caught by the terminal-line rule below.
    """
    fence_open = False
    last_line: str | None = None
    for line in text.splitlines():
        if not line.strip():
            continue
        last_line = line
        if line.lstrip().startswith("```"):
            fence_open = not fence_open
    if fence_open:  # odd number of fence lines = an unclosed fence
        return True
    if last_line is None:
        return False
    return not _line_is_terminal(last_line)


def _spec_preflight(spec: str | None, kind: str = StoryKind.CODE) -> str | None:
    """Deterministic gate before the AI spec review. Returns a
    machine-readable rejection reason, or None when the spec may be reviewed.

    Placeholder lines ('[System: …]') are stripped first, so a
    placeholder-only spec is 'empty', not 'missing sections'. Code stories
    additionally owe every mandatory section; info/prep deliverables (a
    document, child stories) do not.
    """
    text = strip_placeholders(spec or "")
    if not text.strip():
        return "spec empty after placeholder stripping"
    if kind == StoryKind.CODE:
        missing = _missing_spec_section(text)
        if missing:
            return f"missing section: {missing.lstrip('#').strip()}"
    if _truncated_spec(text):
        return "spec truncated"
    return None


# ---- acceptance criteria numbering ---------------------------------------

_NUMBERED_AC_RE = re.compile(r"^\s*\d+[.)]\s")
_AC_COVERAGE_RE = re.compile(r"^AC\s+(\d+)\s*:\s*(.*)$", re.IGNORECASE)


def _strip_ac_number(ac: str) -> str:
    """Drop an item's own leading number so renumbering it 1..n never stacks
    ('1. 1. text'). The item's text is what matters to the reviewer."""
    match = _NUMBERED_AC_RE.match(ac)
    return ac[match.end() :].strip() if match else ac


def _split_acceptance(acceptance: str | None) -> list[str]:
    """Split the story's acceptance text into criteria, preserving the
    numbering the reviewer is told to echo back.

    When any line starts with '<n>.' / '<n>)', each such line begins one
    criterion and every following line belongs to it (sub-bullets, wrapped
    text). Without numbered items, each non-empty line is one criterion.
    """
    lines = [ln for ln in (acceptance or "").splitlines() if ln.strip()]
    if not lines:
        return []
    if not any(_NUMBERED_AC_RE.match(ln) for ln in lines):
        return [ln.strip() for ln in lines]
    items: list[str] = []
    for line in lines:
        if _NUMBERED_AC_RE.match(line):
            items.append(line.strip())
        elif items:
            items[-1] += "\n" + line.rstrip()
        else:
            # prose preamble ahead of the first numbered item
            items.append(line.strip())
    return items


def _uncovered_ac(review: str, n: int) -> str | None:
    """The first explicitly uncovered acceptance criterion in a review.

    Only an explicit 'AC <n>: NOT COVERED' line overrides the verdict — a
    reply with no coverage block at all falls back to the verdict line, which
    keeps the spec review fail-open. Returns the rejection reason, or None.
    """
    for raw in review.splitlines():
        match = _AC_COVERAGE_RE.match(raw.strip())
        if not match:
            continue
        number = int(match.group(1))
        if 1 <= number <= n and "not covered" in match.group(2).lower():
            return f"AC {number} not covered by spec"
    return None


_REASON_LINE_RE = re.compile(r"^Reason\s+(\d+)\s*:\s*(.*)$", re.IGNORECASE)


def _is_human_reject_note(note, *, allow_agents: bool = False) -> bool:
    """True for a note that is a real human reject reason: it has a `reason`,
    no `kind` key (diagnostics such as `proc_cleanup` carry one), is not
    `feedback: False` bookkeeping and is not authored by a pipeline agent
    (`allow_agents`: the coder's rework prompt also wants the code reviewer's
    rejection). A `phase: verify` note without `by` is the advisory
    test-count flag, never a reason (stored ones have no `feedback`)."""
    if not isinstance(note, dict) or not note.get("reason"):
        return False
    if "kind" in note or note.get("feedback") is False:
        return False
    if note.get("phase") == "verify" and not note.get("by"):
        return False
    return allow_agents or note.get("by") not in AGENT_AUTHORS


def _code_gate_reasons(db, story_id: str) -> list[str]:
    """Human reject reasons recorded at the CODE gate for this execution
    round, verbatim, deduplicated, in order.

    The cut-off is the newest `spec_approved` marker: approving the spec is
    the moment execution starts, so every operator note after it is an
    objection to reviewed CODE. Notes carrying `gate` (the code-reject
    bookkeeping marker written by POST /reject) have no `reason` key and are
    skipped by construction, as are agent diagnostics (AGENT_AUTHORS) and
    `feedback: False` bookkeeping — same filters as `_reject_feedback`.
    """
    marker = db.exec(
        select(StoryEvent.id)
        .where(StoryEvent.story_id == story_id, StoryEvent.kind == "spec_approved")
        .order_by(StoryEvent.id.desc())
    ).first()
    since = marker or 0
    reasons: list[str] = []
    for event in db.exec(
        select(StoryEvent)
        .where(
            StoryEvent.story_id == story_id,
            StoryEvent.kind == "note",
            StoryEvent.id > since,
        )
        .order_by(StoryEvent.id)
    ).all():
        try:
            data = json.loads(event.data)
        except ValueError:
            continue
        if not _is_human_reject_note(data):
            continue
        reason = data["reason"]
        if reason not in reasons:
            reasons.append(reason)
    return reasons


def _latest_note_value(db, story_id: str, key: str, whole: dict | None = None):
    """The `key` value of the newest note event carrying that key (None when
    there is none); with `whole`, the subset of its keys that `whole` has.
    The SQL substring filter only narrows the rows; the JSON check decides."""
    for event in db.exec(
        select(StoryEvent)
        .where(
            StoryEvent.story_id == story_id,
            StoryEvent.kind == "note",
            StoryEvent.data.contains(f'"{key}"', autoescape=True),
        )
        .order_by(StoryEvent.id.desc())
    ):
        try:
            data = json.loads(event.data or "{}")
        except ValueError:
            continue
        if isinstance(data, dict) and key in data:
            if whole is not None:
                return {k: data.get(k) for k in whole}
            return data[key]
    return None


def _coder_feedback(db, story_id: str) -> str | None:
    """The newest rejection reason for the coder's rework prompt: the newest
    note after the last `spec_approved` marker that carries a `reason`, with
    its author. Bookkeeping notes are skipped -- a run's worktree note, the
    code-gate marker (`gate`), `feedback: False` diagnostics -- so they can
    never hide the reason behind them. None when no reason was given since
    the spec was approved (a first run, or a spec-stage gripe)."""
    marker = db.exec(
        select(StoryEvent.id)
        .where(StoryEvent.story_id == story_id, StoryEvent.kind == "spec_approved")
        .order_by(StoryEvent.id.desc())
    ).first()
    for event in db.exec(
        select(StoryEvent)
        .where(
            StoryEvent.story_id == story_id,
            StoryEvent.kind == "note",
            StoryEvent.id > (marker or 0),
        )
        .order_by(StoryEvent.id.desc())
    ).all():
        try:
            data = json.loads(event.data or "{}")
        except ValueError:
            continue
        if _is_human_reject_note(data, allow_agents=True):
            return f"(from {data.get('by', 'reviewer')}): {data['reason']}"
    return None


# a numbered point inside a human reject reason, at a line start OR inline
# ("1. X 2. Y" is two points). Over-splitting prose like "3. the latch" is
# accepted: the split points stay verbatim, only the numbering moves.
_REASON_POINT_SPLIT_RE = re.compile(r"\d+[.)]\s+")

# first-person epistemic hedges that disqualify an otherwise-ADDRESSED
# point: a reviewer who "cannot falsify" or who "assumed" a point has not
# verified it, and doubt beats ADDRESSED (and outranks file:line evidence —
# a citation cannot make an unverified claim verified). Plain descriptions
# ("no evidence", "assumption", "unclear") are NOT doubt: they describe as
# often as they hedge, and an ADDRESSED answer without a citation now
# rejects on the missing file:line evidence instead. Substring match,
# case-insensitive; this list is the authoritative doubt definition.
_DOUBT_MARKERS = (
    "cannot falsify",
    "cannot verify",
    "can't verify",
    "assumed",
    "not verified",
)

# consecutive AI code-review rejections before the story parks at the human
# gate instead of requeueing — the coder/reviewer pair must not ping-pong
# forever over the same unanswered point. Fixed per story, like
# `spec_reject_limit`'s loop bound but hardcoded: a backstop, not a tunable.
CODE_REVIEW_REJECT_LIMIT = 2


def _reason_points(reasons: list[str]) -> list[str]:
    """Split human reject reasons into individually checkable points.

    One human objection can carry several numbered points, written across
    lines ("1. X\\n2. Y") or inline in a single line ("1. X 2. Y"). Every
    numbered marker starts a new point wherever it sits; a reason with no
    numbered marker at all is one point; non-numbered continuation lines
    append to the point above them (wrapped text, sub-bullets). Each point is
    stripped of its own leading number so the renumbered checklist never
    stacks ('1. 1. X')."""
    points: list[str] = []

    def _push(text: str) -> None:
        text = text.strip()
        if text:
            points.append(_strip_ac_number(text))

    for reason in reasons:
        for line in (reason or "").splitlines():
            segments = _REASON_POINT_SPLIT_RE.split(line)
            head = segments[0]
            if head.strip():
                # prose ahead of the first marker on this line: a
                # continuation of the point above, or the reason's own
                # opening when no point exists yet
                if points:
                    points[-1] += "\n" + head.rstrip()
                else:
                    _push(head)
            for segment in segments[1:]:
                _push(segment)
    return points


def _point_head(point: str) -> str:
    """The first line of a point, capped, so a rejection note stays readable
    while still naming the point it is about."""
    first = next((ln.strip() for ln in point.splitlines() if ln.strip()), "")
    return first[:160]


def _coder_note_section(note: str | None) -> str:
    """The "## Coder's note" block of the code-review prompt: the coder's
    final completion text, or an explicit marker when it wrote none."""
    body = (note or "").strip() or (
        "(no completion note: the coder ended without a summary)"
    )
    return f"## Coder's note\n{body}"


def _reject_reasons_section(reasons: list[str], points: list[str]) -> str:
    """The '## Human reject reasons to verify' block for the code-review
    prompt.

    Two renderings of the same objections: the reasons exactly as the human
    wrote them (quoted, numbered — verbatim containment stays checkable),
    then the split checklist the reviewer must answer point by point. One
    reason can carry several numbered points; the checklist renumbers them
    1..n and demands per-point evidence, because an approving verdict over a
    silently dropped point is exactly the rubber stamp this block exists to
    prevent.

    Every point is judged against the WHOLE diff the prompt carries, never
    against a slice of it: a fix that lives in any part of the diff is
    ADDRESSED with that part's file:line, and "not in this chunk" is not a
    verdict (incident 50a9f97c: a whole-diff fix marked NOT ADDRESSED
    because it sat in another chunk). A point that only frames the others —
    no change of its own to look for — is answered 'framing — see reasons
    n-m' and needs no citation."""
    return "\n".join(
        [
            "## Human reject reasons to verify",
            "A human rejected the previous version of this code; the coder "
            "claims to have addressed their reasons. Verify each one against "
            "the WHOLE diff you are shown — every point separately, never "
            "as a group, and never against one part of it only.",
            "The human's reasons, verbatim:",
            *[f"> {i}. {reason}" for i, reason in enumerate(reasons, 1)],
            "Points to check, one by one:",
            *[f"{i}. {point}" for i, point in enumerate(points, 1)],
            "For each point above, end your reply with one line "
            "'Reason N: ADDRESSED — <file>:<line>' or "
            "'Reason N: NOT ADDRESSED — why'. "
            "Judge each point against the whole diff: a change that lives "
            "in ANY part of it is ADDRESSED, cited with that part's "
            "<file>:<line>. Say NOT ADDRESSED only when NO part of the "
            "whole diff contains the change — 'not in this chunk' is never "
            "a verdict. "
            "An ADDRESSED line without a <file>:<line> citation counts as "
            "NOT ADDRESSED — the citation is what makes the answer "
            "checkable. "
            "If you cannot point at a file and line, or cannot verify a "
            "point, it is NOT ADDRESSED. "
            "A point that only frames the other points (no change of its "
            "own to look for) is answered 'Reason N: framing — see reasons "
            "n-m' and needs no file:line. "
            "Any missing or NOT ADDRESSED point means REJECTED.",
        ]
    )


# StoryNote authors that are the pipeline's own bookkeeping, never the
# operator's requirements: fubala's run summaries and artefact-guard notes.
# Kept SEPARATE from AGENT_AUTHORS on purpose — the operator-note filter
# must exclude the union (AGENT_AUTHORS ∪ fubala), so narrowing
# AGENT_AUTHORS for some other filter can never leak pipeline notes into
# the code-review prompt as operator requirements.
_PIPELINE_NOTE_AUTHORS = frozenset({"fubala"})


def _is_pipeline_note_author(author: str | None) -> bool:
    """True when a note's author speaks for the pipeline, not the operator.

    AGENT_AUTHORS (defined further down, with the lease constants) covers
    every agent author; _PIPELINE_NOTE_AUTHORS adds fubala's work-log notes
    explicitly so the union stays correct even if AGENT_AUTHORS changes.
    """
    return author in AGENT_AUTHORS or author in _PIPELINE_NOTE_AUTHORS


def _operator_notes_since(db, story_id: str) -> list[tuple[str, str, str]]:
    """Operator work-log notes newer than the newest `spec_approved` marker:
    what the operator asked for since execution started, with the author
    labelled. Pipeline authors (AGENT_AUTHORS ∪ fubala) never qualify —
    their notes are diagnostics, not requirements.

    StoryNote rows carry no event id, so the cut-off compares timestamps,
    UTC-normalized on both sides: SQLite round-trips can drop tzinfo and a
    naive/aware mix would raise instead of comparing.

    Returns `(created_at_iso, author, body)` tuples, oldest first — callers
    label each entry themselves (the code-review block keeps the plain
    `(from author):` label, the coder block adds the creation time)."""
    marker = db.exec(
        select(StoryEvent.created_at)
        .where(StoryEvent.story_id == story_id, StoryEvent.kind == "spec_approved")
        .order_by(StoryEvent.id.desc())
    ).first()
    since = _as_utc(marker)
    notes: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    for note in db.exec(
        select(StoryNote)
        .where(StoryNote.story_id == story_id)
        .order_by(StoryNote.id)
    ).all():
        body = (note.body or "").strip()
        if not body or _is_pipeline_note_author(note.author):
            continue
        # the cutoff first, dedup second: an older duplicate must never
        # swallow a verbatim repost written after the newest spec approval
        if since is not None:
            at = _as_utc(note.created_at)
            if at is not None and at < since:
                continue
        key = (note.author or "", body)
        if key in seen:
            continue
        seen.add(key)
        notes.append((as_utc_iso(note.created_at), note.author or "", body))
    return notes


def _binding_feedback_notes(db, story_id: str) -> list[tuple[int, str, str, str]]:
    """Feedback-marked notes (`as_feedback`) newer than the newest `spec` event:
    decisions the spec writer never saw. The cutoff is the current spec
    revision, not the last coder round, so a rework round keeps them.

    Returns `(note_id, created_at_iso, author, body)`, oldest first, uncapped."""
    spec_id = db.exec(
        select(StoryEvent.id)
        .where(StoryEvent.story_id == story_id, StoryEvent.kind == "spec")
        .order_by(StoryEvent.id.desc())
    ).first()
    notes: list[tuple[int, str, str, str]] = []
    for event in db.exec(
        select(StoryEvent)
        .where(
            StoryEvent.story_id == story_id,
            StoryEvent.kind == "note",
            StoryEvent.id > (spec_id or 0),
        )
        .order_by(StoryEvent.id)
    ).all():
        try:
            data = json.loads(event.data or "{}")
        except ValueError:
            continue
        if not isinstance(data, dict) or not data.get("as_feedback"):
            continue
        note_id = data.get("note_id")
        body = str(data.get("reason") or "").strip()
        if not isinstance(note_id, int) or not body:
            continue
        notes.append((note_id, as_utc_iso(event.created_at), str(data.get("by") or ""), body))
    return notes


BINDING_NOTES_PRECEDENCE = (
    "The coordinator decided these after the spec was written; they "
    "override the spec where they differ:"
)


def _binding_notes_section(notes: list[tuple[int, str, str, str]]) -> str:
    """The '## Coordinator decisions (binding)' block: every feedback note the
    spec writer never saw, author- and time-labelled, body verbatim."""
    return "\n".join(
        [
            "## Coordinator decisions (binding)",
            BINDING_NOTES_PRECEDENCE,
            *[f"- (from {author}, {at}): {body}" for _, at, author, body in notes],
        ]
    )


def _without_binding(
    operator_notes: list[tuple[str, str, str]],
    binding: list[tuple[int, str, str, str]],
) -> list[tuple[str, str, str]]:
    """Operator notes minus those already rendered in the binding section."""
    keys = {(author, body) for _, _, author, body in binding}
    return [n for n in operator_notes if (n[1], n[2]) not in keys]


def _operator_notes_section(notes: list[tuple[str, str, str]]) -> str:
    """The sibling '## Operator notes since spec approval' block for the
    code-review prompt: the notes verbatim (author-labelled), so the reviewer
    checks them like spec requirements."""
    return "\n".join(
        [
            "## Operator notes since spec approval",
            "The operator added these notes after the spec was approved; "
            "they carry the same weight as the spec:",
            *[f"- (from {author}): {body}" for _, author, body in notes],
        ]
    )


_CODER_NOTES_CAP = 8000


def _coder_operator_notes_section(notes: list[tuple[str, str, str]]) -> str:
    """The coder prompt's 'Operator notes since the spec approval' block:
    one note per entry, oldest first, each labelled with author and creation
    time, body verbatim. The notes are the operator's steering written after
    the spec was approved — the coder must follow them like the spec.

    Capped at `_CODER_NOTES_CAP` characters (the whole section, header and
    omission marker included), keeping the NEWEST notes: the latest steering
    wins. When any note was dropped, a one-line marker says so at the top of
    the section — and the marker's own cost is reserved in the budget up
    front, so a section that pays for a marker still fits the cap."""
    header = (
        "## Operator notes since the spec approval (follow them)\n"
        "The operator added these after the spec was approved; they steer "
        "this implementation like the spec does:"
    )
    marker = "(older notes omitted)"
    # the marker renders whenever anything is dropped, so its cost (line +
    # newline) is part of the section from the first cut on: reserving it
    # up front keeps len(section) <= cap in every branch
    used = len(header) + 1 + len(marker) + 1
    kept: list[str] = []
    dropped = False
    # walk newest -> oldest so the cap keeps the newest side; the first note
    # that does not fit cuts EVERYTHING older too — keep-the-newest is
    # all-or-nothing per tail, not a greedy per-note skip that could sneak an
    # older, smaller note in under a newer one that was dropped
    for iso, author, body in reversed(notes):
        entry = f"- [{iso}] (from {author}): {body}"
        cost = len(entry) + 1  # + newline (header/entry separators alike)
        if used + cost > _CODER_NOTES_CAP:
            dropped = True
            break
        used += cost
        kept.append(entry)
    kept.reverse()
    lines = [header]
    if dropped:
        lines.append(marker)
    lines.extend(kept)
    return "\n".join(lines)


# file:line evidence on a 'Reason N:' line. Searched across the whole text
# after 'Reason N:', so the em-dash vs hyphen separator before the citation
# never matters. The citation must LOOK like a path: a name with an
# extension before the colon ("app.py:412", "src/ems/app.py:412") or a known
# extensionless file ("Dockerfile:12"). A bare "12:45" (clock time) or
# "3:1" (ratio) is not evidence — reviewers mention quarter times and
# proportions constantly, and counting them as citations would let an
# unevidenced answer pass the gate.
_EVIDENCE_RE = re.compile(
    r"(?:[A-Za-z0-9_][A-Za-z0-9_./-]*\.[A-Za-z0-9]+|Dockerfile|Makefile):\d+",
    re.IGNORECASE,
)


def _unaddressed_reason(review: str, points: list[str]) -> str | None:
    """The first point of the human's rejection a code review leaves
    unanswered, declares NOT ADDRESSED, hedges, or claims ADDRESSED
    without file:line evidence.

    A point is unaddressed when its 'Reason N:' line is missing (the
    reviewer dropped the point), says NOT ADDRESSED, carries a doubt
    marker ('cannot falsify', 'assumed', ... — doubt beats ADDRESSED and
    outranks evidence: a citation cannot make an unverified claim
    verified), or says ADDRESSED without citing at least one <file>:<line>
    — the citation the prompt contract demands is what makes an answer
    checkable, so a bare 'ADDRESSED' is treated as NOT ADDRESSED.

    A 'Reason N: framing — ...' answer passes without evidence: a framing
    point has no change of its own to cite, so demanding a file:line would
    reject every honest answer (checked before the doubt markers, because
    framing prose can legitimately contain words like 'assumed').

    A reply that engages the checklist at all must answer every point. A
    reply with no per-reason lines whatsoever falls back to the verdict
    line (fail-open parity with the spec review's `_uncovered_ac`), so a
    reviewer who never saw the contract cannot be second-guessed word by
    word — the loop guard (`CODE_REVIEW_REJECT_LIMIT`) bounds the rounds
    instead. Returns the rejection reason, or None.
    """
    answers: dict[int, str] = {}
    for raw in review.splitlines():
        match = _REASON_LINE_RE.match(raw.strip())
        if not match:
            continue
        number = int(match.group(1))
        if 1 <= number <= len(points):
            answers[number] = match.group(2)
    if not answers:
        return None
    for number, point in enumerate(points, 1):
        head = _point_head(point)
        rest = answers.get(number)
        if rest is None:
            return (
                f"Reason {number} not answered by the code review "
                f"— point: {head}"
            )
        lowered = rest.lower()
        if lowered.startswith("framing"):
            # a framing point answers where its substance lives — no
            # change of its own exists to cite, so no evidence is required
            continue
        if "not addressed" in lowered:
            why = lowered.split("not addressed", 1)[1].lstrip(" —-:").strip()
            return (
                f"Reason {number} NOT ADDRESSED — {why} (point: {head})"
                if why
                else f"Reason {number} NOT ADDRESSED by the code review — {head}"
            )
        doubt = next((m for m in _DOUBT_MARKERS if m in lowered), None)
        if doubt is not None:
            return (
                f"Reason {number} answered with '{doubt}', which is not a "
                f"verification — point: {head}"
            )
        if not _EVIDENCE_RE.search(rest):
            return (
                f"Reason {number} claims ADDRESSED without file:line "
                f"evidence — point: {head}"
            )
    return None


def _code_review_rejects(db, story_id: str) -> int:
    """Consecutive AI code-review rejections the human has not yet answered:
    note events the code-review reject path flags `code_review_reject`, newer
    than the newer of the last `spec_approved` marker or the last
    `gate: code` note. Either of those is a human touch — approving a spec or
    objecting to code restarts the conversation — so the counter only
    measures coder/reviewer rounds nobody has looked at yet. Other
    `code-reviewer` notes (a no-change requeue diagnostic, a red verify, a
    missing verdict) are not rejections: they park or take their own path and
    must not spend this guard's budget."""
    events = db.exec(
        select(StoryEvent)
        .where(StoryEvent.story_id == story_id, StoryEvent.kind == "note")
        .order_by(StoryEvent.id)
    ).all()
    cutoff = (
        db.exec(
            select(StoryEvent.id)
            .where(
                StoryEvent.story_id == story_id, StoryEvent.kind == "spec_approved"
            )
            .order_by(StoryEvent.id.desc())
        ).first()
        or 0
    )
    for event in events:
        try:
            data = json.loads(event.data or "{}")
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("gate") == "code":
            cutoff = max(cutoff, event.id or 0)
    rejects = 0
    for event in events:
        if (event.id or 0) <= cutoff:
            continue
        try:
            data = json.loads(event.data or "{}")
        except ValueError:
            continue
        if (
            isinstance(data, dict)
            and data.get("code_review_reject") is True
            and data.get("by") == "code-reviewer"
        ):
            rejects += 1
    return rejects


def _phase_budget(settings: dict, key: str) -> int | None:
    """Per-round output budget for a story phase: the phase setting when set,
    else the gateway's own round budget (Settings.max_output_tokens). An unset
    phase setting must never LOWER the budget the gateway already sends."""
    return int(settings.get(key) or 0) or get_settings().max_output_tokens


def _stage_model_ref(story: Story, settings: dict) -> str:
    """The model ref the story's current stage runs on: `spec_model` for
    in_progress, `review_model` for ai_review, else (or when unset) the
    story's own model. Empty when none is known."""
    key = {
        StoryStatus.IN_PROGRESS: "spec_model",
        StoryStatus.AI_REVIEW: "review_model",
    }.get(story.status)
    stage_model = (settings.get(key) or "").strip() if key else ""
    return stage_model or story.model or ""

# Transport-level failures from the gateway: same patient retry policy as rate
# limits, since they are just as likely to clear on their own. Markers are
# lowercase substrings against the flattened error string — `LiteLLMGateway`
# turns every litellm exception into "[<provider>] <ExcName>: <msg>", so
# exception names and message phrases are what we get to match on. No bare
# "500" marker: it would also match counts like "1500" in unrelated text.
TRANSIENT_MARKERS = (
    "midstream",
    "apiconnection",
    "connection timed out",
    "connection closed",
    "timeout on reading data",
    "internalservererror",
    "internal server error",
    "serviceunavailableerror",
    "service unavailable",
    "internal network failure",
    "try again later",
    # the CLI's "Input must be provided" error (providers/claude_code._fail)
    "started without its prompt",
)


LEASE_RELEASED_BY = "scheduler"
# note authors that are the pipeline itself, never the operator: their
# "reason" notes are diagnostics, not reject feedback for the spec writer
# ("ai-reviewer" is handled separately as the AI source)
REVIEW_WATCHDOG_MARGIN_S = 120.0
AGENT_AUTHORS = frozenset({"code-reviewer", "vendored-guard", LEASE_RELEASED_BY, "fubala"})


def _as_utc(dt: datetime | None) -> datetime | None:
    """Normalize a stored datetime to aware UTC so subtraction can't blow up
    on naive-vs-aware mixes (SQLite round-trips can drop tzinfo)."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


# ---- slot fairness ------------------------------------------------------
#
# Queued stories are not picked in bare updated_at order: a cheap story that
# keeps arriving would starve an expensive one forever. Ranking is
# cost-aware (cheap first) but bounded — anything waiting >= STARVATION_S
# moves to the head of the line regardless of tier.

STARVATION_S = 900  # 15 minutes: max time any queued story waits behind cheaper work

# cheaper tiers win the slot race; unknown/NULL tiers are treated as medium
SKILL_COST_RANK = {"low": 0, "medium": 1, "high": 2}


def past_start_limit(story: Story, now: datetime) -> bool:
    """Startable for SLOT_WAIT_LIMIT_S or longer and still not started."""
    since = _as_utc(story.startable_since)
    return since is not None and (now - since).total_seconds() >= SLOT_WAIT_LIMIT_S


def fair_order_key(story: Story, now: datetime) -> tuple[int, int, int, float, str]:
    """Sort key for queued stories: `_tick` launches the smallest key first.

    The first element is the priority rank. Stories in flight at a restart
    (-2, `resumed_turn` set) go ahead of everything: urgent ones first, then
    the earliest turn. Next, stories past the start wait limit
    (-1, `past_start_limit`) go ahead of the rest: urgent ones first, then
    longest `startable_since` wait. Then urgent stories (0) go ahead of every normal one (1; NULL
    counts as normal), first-in first-out by wait then id, with the skill tier
    ignored. Urgent deliberately outranks the starvation bound; past the start
    wait limit a normal story goes before every urgent one below it, but urgent
    ones past the limit can still hold it back, with no bound. Among normal
    stories: rank 0 = starved (waited >= STARVATION_S),
    rank 1 = fresh; within a rank the cheaper skill tier goes first, then the
    longer wait, then story id so the order is deterministic. Pure: no DB, no
    clock reads — callers pass `now`, which makes the key directly unit-testable and lets the API
    annotate positions with exactly the launch order `_tick` uses.
    Launched stories then wait in `SlotPool`, whose fair-share grant
    (held/weight per project, `max_slots` cap) decides who runs first;
    in the test pool landing stories go first, and urgent waiters share the
    grants with normal ones past the limit, so neither group shuts out the
    other (see `SlotPool`).
    Legacy rows with NULL queued_at fall back to updated_at."""
    if story.resumed_turn is not None:
        urgency = 0 if story.priority == StoryPriority.URGENT else 1
        return (-2, urgency, 0, _as_utc(story.resumed_turn).timestamp(), story.id)
    if past_start_limit(story, now):
        startable_s = (now - _as_utc(story.startable_since)).total_seconds()
        urgency = 0 if story.priority == StoryPriority.URGENT else 1
        return (-1, urgency, 0, -startable_s, story.id)
    entered = _as_utc(story.queued_at or story.updated_at) or story.updated_at
    wait_s = max((now - entered).total_seconds(), 0.0)
    if story.priority == StoryPriority.URGENT:
        return (0, 0, 0, -wait_s, story.id)
    starved = 0 if wait_s >= STARVATION_S else 1
    cost = SKILL_COST_RANK.get(story.skill or "medium", 1)
    return (1, starved, cost, -wait_s, story.id)


# note body prefixes that record why a dependency was superseded (stories.py
# supersede/decline/merge_into, projects.py cycle abandon)
_SUPERSEDE_NOTE_PREFIXES = ("Superseded: ", "Declined: ", "Merged into ")


def _dependencies_block(db: Session, story: Story) -> str:
    """`## Dependencies at pickup` for the spec prompt: id, title and current
    status of every depends_on entry, plus the recorded reason for a
    superseded one. "" without dependencies (prompt byte-identical)."""
    dep_ids = json.loads(story.depends_on or "[]")
    if not dep_ids:
        return ""
    lines = ["## Dependencies at pickup", ""]
    for dep_id in dep_ids:
        dep = db.get(Story, dep_id)
        if dep is None:
            lines.append(f"- {dep_id}: (not found)")
            continue
        line = f"- {dep.id}: {dep.title} (status {dep.status})"
        if dep.status == StoryStatus.SUPERSEDED:
            reason = "(no reason recorded)"
            notes = db.exec(
                select(StoryNote)
                .where(StoryNote.story_id == dep.id)
                .order_by(StoryNote.id.desc())
            ).all()
            for note in notes:
                if note.body.startswith(_SUPERSEDE_NOTE_PREFIXES):
                    reason = note.body.removeprefix("Superseded: ").removeprefix(
                        "Declined: "
                    )
                    break
            line += f" reason: {reason}"
        lines.append(line)
    return "\n".join(lines)


def epic_rank_order(
    ordered: list[Story],
    ranks: dict[str, int],
    aged: set[str] | None = None,
    marked: set[str] | None = None,
) -> list[Story]:
    """Re-sort `ordered` (already in `fair_order_key` order) inside each project.

    A project keeps the list positions it holds; its stories are reassigned
    to them by (urgent first, epic rank, existing position); the `aged` ids
    (past the start wait limit) go before all of those, by (urgent first,
    existing position), epic rank ignored, and the `marked` ids (in flight at
    a restart) before the aged ones, in the same way. Stories of
    different projects are never compared, so the cross-project sequence is
    unchanged. Pure: returns a new list."""
    slots: dict[str | None, list[int]] = {}
    for i, story in enumerate(ordered):
        slots.setdefault(story.project_id, []).append(i)
    aged = aged or set()
    marked = marked or set()
    result = list(ordered)
    for indices in slots.values():
        members = sorted(
            indices,
            key=lambda i: (0, ordered[i].priority != StoryPriority.URGENT, 0, i)
            if ordered[i].id in marked
            else (1, ordered[i].priority != StoryPriority.URGENT, 0, i)
            if ordered[i].id in aged
            else (
                2,
                ordered[i].priority != StoryPriority.URGENT,
                ranks.get(ordered[i].id, 0),
                i,
            ),
        )
        for slot, i in zip(indices, members, strict=True):
            result[slot] = ordered[i]
    return result


def epic_ranks(db: Session, stories: list[Story]) -> dict[str, int]:
    """Epic rank per story id, one query. The epic_projects rank of the
    story's epic and project; the project's maintenance_rank (NULL = 0) for
    a maintenance epic, no epic, no link or an unranked link."""
    ids = [s.id for s in stories]
    if not ids:
        return {}
    rows = db.exec(
        select(
            Story.id,
            Epic.is_maintenance,
            EpicProject.rank,
            Project.maintenance_rank,
        )
        .outerjoin(Epic, Epic.id == Story.epic_id)
        .outerjoin(
            EpicProject,
            (EpicProject.epic_id == Story.epic_id)
            & (EpicProject.project_id == Story.project_id),
        )
        .outerjoin(Project, Project.id == Story.project_id)
        .where(Story.id.in_(ids))
    ).all()
    ranks: dict[str, int] = {}
    for sid, maintenance, link_rank, maint_rank in rows:
        if maintenance or link_rank is None:
            ranks[sid] = maint_rank or 0
        else:
            ranks[sid] = link_rank
    return ranks


def order_queued(db: Session, stories: list[Story], now: datetime) -> list[Story]:
    """Launch order: `fair_order_key`, then urgent/epic rank inside each project."""
    ordered = sorted(stories, key=lambda s: fair_order_key(s, now))
    aged = {s.id for s in ordered if past_start_limit(s, now)}
    marked = {s.id for s in ordered if s.resumed_turn is not None}
    return epic_rank_order(ordered, epic_ranks(db, stories), aged, marked)


def queued_pickup_order(db: Session, *, now: datetime | None = None) -> list[Story]:
    """Queued internal stories with dependencies met, in launch order.

    Shared by `_tick` (which orders its queued candidates with the same
    `order_queued`) and the stories API (queue_position): `fair_order_key`
    across projects, then urgent first and epic rank inside each project's
    slots. `_tick` launches in this order, and the actual run order comes from the `SlotPool`
    fair-share grant; in the test pool landing stories go first (see
    `SlotPool`).

    Known imprecision: the runner's in-memory `_backoff` map and `_running`
    set are invisible here, so a story under rate-limit backoff (or one whose
    task is winding down) may hold a position it cannot take this instant.
    The board refreshes on the next list fetch; the error is transient."""
    now = now or utcnow()
    # the ordering needs no long text; the API calls this on every list
    heavy = (
        Story.description,
        Story.acceptance,
        Story.spec,
        Story.spec_history,
        Story.verify_result,
        Story.ai_review,
        Story.coder_note,
        Story.evidence,
    )
    stories = db.exec(
        select(Story)
        .where(
            Story.status == StoryStatus.QUEUED,
            or_(Story.kind.is_(None), Story.kind != StoryKind.TASK),
            or_(
                Story.execution.is_(None),
                Story.execution == StoryExecution.INTERNAL,
            ),
        )
        .options(*(defer(column) for column in heavy))
    ).all()
    disabled = {p.id for p in db.exec(select(Project)).all() if p.enabled is False}
    deps = {s.id: json.loads(s.depends_on or "[]") for s in stories}
    dep_ids = {dep_id for ids in deps.values() for dep_id in ids}
    done = {
        dep_id
        for dep_id, status in db.exec(
            select(Story.id, Story.status).where(Story.id.in_(dep_ids))
        ).all()
        if status == StoryStatus.DONE
    } if dep_ids else set()
    ready = [
        s for s in stories
        if s.project_id not in disabled and all(dep_id in done for dep_id in deps[s.id])
    ]
    return order_queued(db, ready, now)


# Watchdog: seconds of stream silence (time.monotonic-based) after which an
# in-flight run is considered hung, cancelled and requeued. Module-level so
# tests can monkeypatch it.
WATCHDOG_TIMEOUT = 15 * 60

# Grace added on top of a bounded phase's own timeout when the watchdog is
# floored for a run inside that phase (verify subprocess, guarded tool call,
# headless CODE run — all silent by nature, all carrying their own
# wall-clock bound): the phase gets its full bound plus this margin to
# resolve itself before the silence clock may cancel the run again. The
# 27 Oct incident: prod verifies at 850-900s against a 900s watchdog killed
# ~60 healthy coder rounds. Module-level so tests can monkeypatch it.
WATCHDOG_PHASE_MARGIN = 60.0

# Provider usage-limit holds: a headless CODE run that requeues on a 429
# usage-limit answer also holds the PROVIDER (not just the story) until the
# stated reset time, so sibling stories on the same provider wait instead of
# each burning a run into the same wall. No plausible reset was parsed (or a
# nonsensical one: past, >24h out) -> the fallback; a stated reset is never
# trusted past the provider's quota window cap (a bogus far-future timestamp
# must not park the board for a day). Module-level so tests can monkeypatch.
PROVIDER_HOLD_FALLBACK_SECONDS = 900
PROVIDER_HOLD_MAX_SECONDS = 5 * 3600
# reason prefix of the short probe hold `_handle_unrecognized_model` writes;
# an active hold whose reason does not start with it is a real limit hold
PROBE_HOLD_REASON_PREFIX = "probable Max limit (unrecognized_model)"
# probe hold length when the hold env var is unset or invalid
UNRECOGNIZED_MODEL_HOLD_DEFAULT_SECONDS = 900


def unrecognized_model_hold_seconds() -> int:
    """Probe hold in seconds for an unrecognized_model exit, read at call
    time; a non-integer or non-positive value falls back to the default."""
    try:
        hold = int(os.environ.get("FUBALA_UNRECOGNIZED_MODEL_HOLD_S", ""))
    except ValueError:
        return UNRECOGNIZED_MODEL_HOLD_DEFAULT_SECONDS
    return hold if hold > 0 else UNRECOGNIZED_MODEL_HOLD_DEFAULT_SECONDS

# bus kinds that count as "the run is still alive"
WATCHDOG_ACTIVITY_KINDS = ("story_log", "story_progress")


_BARE_429 = re.compile(r"\b429\b")
RATE_LIMIT_CODES = ("1302", "rate_limit_error", "rate_limit_exceeded")
CONTEXT_MARKERS = (
    "contextwindowexceedederror",
    "context_length_exceeded",
    "prompt is too long",
    "maximum context length",
)
TIMEOUT_MARKERS = (
    "timeout",
    "timed out",
    "apiconnection",
    "connection closed",
    "midstream",
)
PROVIDER_MESSAGE_MAX_CHARS = 500


def _is_rate_limit_error(error: str) -> bool:
    lowered = (error or "").lower()
    return any(marker in lowered for marker in RATE_LIMIT_MARKERS) or bool(
        _BARE_429.search(lowered)
    )


def _is_billing_error(error: object) -> bool:
    """A provider billing/credit failure (402, empty balance, exhausted quota).
    Checked before rate limits: insufficient_quota arrives as a 429."""
    if getattr(error, "http_status", None) == 402:
        return True
    lowered = str(error or "").lower()
    return any(m in lowered for m in BILLING_MARKERS)


def _is_infra_error(error: str) -> bool:
    """True when the provider/credential layer is broken, not the story.

    Rate limits are checked first by callers (and never appear here): a 429
    with an auth flavour is a quota problem, which requeues with backoff."""
    lowered = (error or "").lower()
    return any(marker in lowered for marker in INFRA_MARKERS)


def _is_transient_error(error: str) -> bool:
    """Rate limits AND dropped/timed-out connections both requeue with backoff."""
    lowered = (error or "").lower()
    return _is_rate_limit_error(error) or any(
        marker in lowered for marker in TRANSIENT_MARKERS
    )


def _has_provider_facts(error: object) -> bool:
    return any(
        getattr(error, attr, None) is not None
        for attr in ("http_status", "error_type", "provider_code")
    )


def classify_provider_error(error: object) -> str:
    """One of rate_limit | server_error | timeout | context_too_large | infra |
    hard. Facts-first: a GatewayError carrying http_status / error_type /
    provider_code is classified on those (a bare "rate limit" in a 500's prose
    is NOT a rate limit). Substring markers are the fallback for errors
    without facts (echo/fake gateways, string-only errors)."""
    if isinstance(error, OutputLimitError):
        return "hard"  # before the markers: the limit may read as "401" or "1302"
    text = str(error or "")
    lowered = text.lower()
    if _is_billing_error(error):
        return "infra"
    if not _has_provider_facts(error):
        if _is_rate_limit_error(text):
            return "rate_limit"
        if any(m in lowered for m in CONTEXT_MARKERS):
            return "context_too_large"
        if _is_infra_error(text):
            return "infra"
        if any(m in lowered for m in TRANSIENT_MARKERS):
            return "timeout" if any(m in lowered for m in TIMEOUT_MARKERS) else "server_error"
        return "hard"
    status = getattr(error, "http_status", None)
    code = (getattr(error, "provider_code", None) or "").lower()
    etype = (getattr(error, "error_type", None) or "").lower()
    if status == 429 or code in RATE_LIMIT_CODES or etype == "ratelimiterror":
        return "rate_limit"
    if (
        (isinstance(status, int) and 500 <= status < 600)
        or etype in ("internalservererror", "serviceunavailableerror")
        or (status is None and any(m in lowered for m in TRANSIENT_MARKERS)
            and not any(m in lowered for m in TIMEOUT_MARKERS))
    ):
        return "server_error"
    if "timeout" in etype or (
        status is None and any(m in lowered for m in TIMEOUT_MARKERS)
    ):
        return "timeout"
    if etype == "contextwindowexceedederror" or any(m in lowered for m in CONTEXT_MARKERS):
        return "context_too_large"
    if status in (401, 403) or _is_infra_error(text):
        return "infra"
    return "hard"


def _provider_facts(
    error: object, classification: str, prompt_tokens_cumulative: int | None
) -> dict:
    """The raw provider facts recorded on a status event."""
    facts = {
        "http_status": getattr(error, "http_status", None),
        "error_type": getattr(error, "error_type", None),
        "provider_code": getattr(error, "provider_code", None),
        "message": redact_secrets(str(error or ""))[:PROVIDER_MESSAGE_MAX_CHARS],
        "model": getattr(error, "model", None),
        "prompt_tokens": getattr(error, "prompt_tokens", None),
        "classification": classification,
    }
    if prompt_tokens_cumulative is not None:
        facts["prompt_tokens_cumulative"] = prompt_tokens_cumulative
    return facts


LOCK_STAMP_NAME = ".fubala-lock-stamp"


def _is_npm_project(dir_path: Path) -> bool:
    """A dir where `npm ci` is meaningful: package.json AND its lockfile.

    Requiring both matters: `npm ci` refuses to run without a package.json,
    and repos carry stray committed lockfiles (a coder artifact) that would
    otherwise look like a forever-stale project and disable skipping for the
    whole worktree."""
    return (dir_path / "package.json").is_file() and (
        dir_path / "package-lock.json"
    ).is_file()


def _npm_project_dirs(ws: Path) -> list[Path]:
    """The workspace itself plus its immediate children that look like
    npm projects (a `package-lock.json` pins their dependencies)."""
    dirs = [ws] if _is_npm_project(ws) else []
    try:
        for child in sorted(ws.iterdir()):
            if child.is_dir() and _is_npm_project(child):
                dirs.append(child)
    except OSError:
        pass  # unreadable worktree: fall back to whatever we resolved
    return dirs


def _lock_hash(path: Path) -> str | None:
    """sha256 hex of a package-lock.json, or None when it doesn't exist."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _stamp_path(pkg: Path) -> Path:
    """The stamp records the lockfile hash of the last successful `npm ci`.

    It lives INSIDE node_modules on purpose: node_modules is gitignored
    everywhere and dies with every reinstall, so the stamp can never be
    committed by workspaces.commit or outlive the modules it describes."""
    return pkg / "node_modules" / LOCK_STAMP_NAME


def _stale(pkg: Path) -> bool:
    """True when `npm ci` must actually run in this package dir: no
    node_modules, no stamp, or a lockfile that changed since the stamp.

    Hand-edited node_modules under an unchanged lockfile are the accepted
    blind spot — the stamp only promises npm-ci semantics, not module
    integrity."""
    lock = _lock_hash(pkg / "package-lock.json")
    if lock is None:
        return False  # not an npm project; nothing to skip
    nm = pkg / "node_modules"
    if not nm.is_dir():
        return True
    try:
        stamped = _stamp_path(pkg).read_text().strip()
    except OSError:
        return True
    return stamped != lock


def _write_stamps(ws: Path) -> None:
    """Record the current lockfile hash for every npm dir that has modules.

    Called after a verify round exits 0, so the NEXT round can skip
    `npm ci`. Failures are silently ignored — a missing stamp just means
    the next round installs again."""
    for pkg in _npm_project_dirs(ws):
        lock = _lock_hash(pkg / "package-lock.json")
        if lock is None or not (pkg / "node_modules").is_dir():
            continue
        try:
            _stamp_path(pkg).write_text(f"{lock}\n")
        except OSError as e:
            log.debug("lock stamp for %s not written: %s", pkg, e)


def _prepare_verify(ws: Path, command: str) -> tuple[str, str]:
    """Warm-verify guard: return (command_to_run, skip_note).

    When every npm project dir in the worktree is up to date with its
    lockfile stamp, the exact `npm ci` token is replaced by the shell no-op
    `:` so the rest of the command (flags, `&&` chains) keeps working.
    Anything stale — or no npm projects at all — runs the command verbatim:
    with nothing to key a stamp off, rewriting would silently convert a
    failing `npm ci` (e.g. a missing lockfile) into a green round and change
    the command's exit-code meaning.

    The regex matches the token on word boundaries only, so `npm ci` inside
    a longer word or a quoted string that happens to contain it adjacent to
    other characters is left alone; a genuinely quoted `npm ci` (e.g. inside
    an echo) is still a known, accepted edge — verify commands come from
    the operator's own settings, not from agent output."""
    try:
        pkg_dirs = _npm_project_dirs(ws)
        fresh = bool(pkg_dirs) and all(not _stale(pkg) for pkg in pkg_dirs)
    except OSError:
        fresh = False
    if not fresh:
        return command, ""
    guarded, count = re.subn(r"\bnpm ci\b", ":", command)
    if not count:
        return command, ""
    return guarded, "[verify] npm ci skipped (lockfile unchanged)\n"


def _cwd_in_repo(workspace_path: Path) -> str:
    """The workspace path relative to its git toplevel ('' when it IS the
    toplevel) -- where the pod's repo checkout maps it."""
    res = subprocess.run(
        ["git", "-C", str(workspace_path), "rev-parse", "--show-prefix"],
        capture_output=True,
        text=True,
        timeout=30,
        env=workspaces.git_env(),
    )
    return res.stdout.strip().strip("/") if res.returncode == 0 else ""


def _run_verify_command(
    workspace_path: Path,
    command: str,
    timeout: float,
    project_root: str | None = None,
    story_id: str | None = None,
    executor: procs.Executor | None = None,
    *,
    allow_local: bool,
) -> tuple[int, str]:
    """Run the operator-configured verify command in the worktree (trusted:
    configured explicitly, unlike agent-requested commands).

    Warm verify: npm and uv share the repo-level cache dirs (see
    workspaces.shared_cache_env), and `npm ci` is skipped when the lockfile
    is unchanged since the last green round. Command text, timeout and the
    rc semantics are otherwise untouched — a stale worktree runs exactly
    what the operator configured.

    Process groups: the command runs in its OWN session (see app.procs), so a
    timeout kills the shell AND its whole tree (pytest's xdist workers, npm's
    helpers) instead of orphaning them. `story_id` additionally registers the
    group so StoryRunner.cancel/stop and the /proc sweep can reach it; it
    defaults to None for call sites with no story in flight — the group is then
    still timeout-killable, which covers the incident class.

    `executor` (worker pods): None means the in-process LocalExecutor, exactly
    the behaviour above. A pod executor ships the worktree into a per-run pod
    and runs there; a fresh pod has no node_modules, so the npm-ci skip and the
    lock stamps are bypassed. Any pod problem (PodUnavailable) reruns THIS
    verify in-process, and the executor stays disabled for the rest of the run.

    `allow_local=False` (run_executor=pod): nothing runs in the server process;
    every local path raises FallbackCapFull with the reason in `.note`.

    Sync signature kept on purpose (test_event_loop_responsiveness pins it):
    the verify stage runs it through asyncio.to_thread.
    """
    reason = getattr(executor, "unavailable_reason", None) or "no worker pod executor"
    disabled = getattr(executor, "disabled", False)
    if (
        allow_local
        and disabled
        and executor.is_pod
        and pods.local_fallback_disabled(executor.settings)
    ):
        raise pods.FallbackCapFull("fallback cap 0: no local verify")
    if executor is not None and executor.is_pod and not disabled:
        try:
            executor.prepare()
            executor.sync_workspace(workspace_path)  # type: ignore[attr-defined]
            return executor.run(
                pods.add_maxprocesses(command),
                _cwd_in_repo(workspace_path),
                None,
                timeout,
            )
        except pods.PodUnavailable as e:
            reason = str(e)
            if allow_local and pods.local_fallback_disabled(executor.settings):
                raise pods.FallbackCapFull("fallback cap 0: no local verify") from e
            # fall through to the in-process path below
        except (OSError, subprocess.SubprocessError) as e:
            executor.close()
            reason = str(e)
            then = "running in-process" if allow_local else "the run waits"
            log.warning("worker pod verify failed (%s); %s", e, then)
    if not allow_local:
        waiting = pods.FallbackCapFull(f"{POD_WAIT_PREFIX}: {reason}")
        waiting.note = redact_secrets(str(waiting))
        raise waiting
    guarded, note = (
        _prepare_verify(workspace_path, command) if project_root else (command, "")
    )
    # never None: procs would then copy os.environ unscrubbed
    env = workspaces.scrub_child_env(
        {**os.environ, **workspaces.shared_cache_env(project_root)}
        if project_root
        else {**os.environ}
    )
    rc, output = procs.LocalExecutor(workspace_path, story_id).run(
        guarded, "", env, timeout
    )
    if rc == 0:
        _write_stamps(workspace_path)
    return rc, note + output

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"
CODER_PROMPT = PROMPTS_DIR / "coder.md"
CODE_REVIEWER_PROMPT = PROMPTS_DIR / "code_reviewer.md"


def resolve_verify_command(
    db: Session, project_id: str | None, story_id: str | None = None
) -> tuple[str, float]:
    """The verify command + timeout for a story's project: the app-wide
    `verify_command` setting, overridden by `project.verify_command`.

    Extracted from _verify_and_fix so the coder's run_verify tool resolves
    through the SAME source — the tool and the verify stage cannot drift."""
    settings = load_settings(db.get_bind())
    command = (settings.get("verify_command") or "").strip()
    timeout = float(settings.get("verify_timeout", 600))
    if project_id:
        project = db.get(Project, project_id)
        if project is not None and (project.verify_command or "").strip():
            command = project.verify_command.strip()
    # a story in a prototype epic (target_branch set) verifies with the epic's
    # scoped command; promote stories and stories targeting main keep the project's
    story = db.get(Story, story_id) if story_id else None
    if story is not None and not story.promote_of_epic and story.epic_id:
        epic = db.get(Epic, story.epic_id)
        if (
            epic is not None
            and (epic.target_branch or "").strip()
            and (epic.verify_command or "").strip()
        ):
            command = epic.verify_command.strip()
    return command, timeout


def resolve_test_command(db: Session, project_id: str | None) -> str:
    """The project's declared TEST command for the coder's run_tests tool.

    Project override ONLY — unlike verify_command there is no app-wide
    default, so an unset project simply gets no tool. The Python version
    lives inside the command text (`uv run --python 3.15 ... pytest -q`):
    one source of truth, no drift with a separate column."""
    if not project_id:
        return ""
    project = db.get(Project, project_id)
    if project is None:
        return ""
    return (project.test_command or "").strip()


def test_command_prompt_line(test_command: str) -> str:
    """The single line appended to the coder prompt when a test command is
    declared — the coder must know the exact command without guessing (and
    never stall on `uv` allowlists / $HOME interpreter installs)."""
    cmd = (test_command or "").strip()
    if not cmd:
        return ""
    return (
        "=== TESTS ===\n"
        f"This project's test command is: `{cmd}`\n"
        "Run it with the run_tests tool (no permission request needed); pass "
        "`paths` (e.g. ['tests/test_x.py']) to run individual files, omit it "
        "for the full suite."
    )


# path segments that mean "the coder vendored a dependency tree instead of
# declaring it": the 16 Oct lesson (node_modules / site-packages / .venv
# dumps reaching review, unflagged, as 10k-file diffs)
VENDORED_SEGMENTS = ("site-packages", "node_modules", ".venv")
# a `.local-` prefix (e.g. `.local-lib`, `.local-share`) is the classic shape
# of a copied venv/user tree renamed to dodge obvious detection
VENDORED_PREFIX = ".local-"
# more than this many added files is a scaffold/dump, not an implementation —
# flagged for judgment, never silently discarded
MAX_ADDED_FILES = 200
# how many unstaged artefact paths the warning StoryNote names before
# switching to "(+N more)" — notes are capped at 8192 bytes
ARTEFACT_NOTE_PATH_CAP = 20


def artefact_note_body(paths: list[str]) -> str:
    """Pure text of the warning note for artefacts kept out of a commit."""
    shown = [p for p in paths][:ARTEFACT_NOTE_PATH_CAP]
    more = len(paths) - len(shown)
    listing = ", ".join(shown) + (f" (+{more} more)" if more > 0 else "")
    return (
        "build artefacts were kept OUT of the coder commit by fubala's "
        "pre-commit guard (unstage of build/, dist/, .venv/ or *.egg-info/): "
        f"{listing}. The files are still on disk in the worktree — declare "
        "dependencies in the project's manifest instead of committing them."
    )


def vendored_guard(paths: list[str]) -> str | None:
    """Pure guard over the coder's added file paths (vs base_ref).

    Returns a violation reason when any added path carries a vendored
    segment (`site-packages`, `node_modules`, `.venv`) or a `.local-`-prefixed
    segment, or when more than MAX_ADDED_FILES files were added. The reason
    samples offending paths so the coder (and the human, on escalation) can
    judge — legit large diffs (scaffolds, snapshots) exist. None = clean.
    """
    offending: list[str] = []
    for path in paths:
        segments = Path(path).parts or (path,)
        if any(
            seg in VENDORED_SEGMENTS or seg.startswith(VENDORED_PREFIX)
            for seg in segments
        ):
            offending.append(path)
    if offending:
        samples = ", ".join(offending[:5])
        return (
            "vendored dependency dump detected: added path(s) "
            f"{samples}"
            f" ({len(offending)} file(s) under vendored segments like "
            f"{', '.join(VENDORED_SEGMENTS)} / {VENDORED_PREFIX}*). Never install or "
            "vendor packages into the worktree — declare dependencies in the "
            "project's manifest instead; remove the vendored files."
        )
    if len(paths) > MAX_ADDED_FILES:
        samples = ", ".join(paths[:5])
        return (
            f"mass file addition detected: {len(paths)} added files (limit "
            f"{MAX_ADDED_FILES}); sample: {samples}. If this diff is legitimate "
            "(scaffold, snapshots, generated data), say so when re-answering — "
            "a repeat offense escalates to human review."
        )
    return None


# per-file threshold for the code review: a diff up to this many chars goes to
# the reviewer whole in one prompt, a larger one goes one file per turn. The
# diff is never truncated either way.
DIFF_CHUNK_SIZE = 60_000


def split_diff_files(diff_text: str) -> list[str]:
    """One whole file diff ('diff --git ' block) per item, never cut inside a
    file. Text before the first header goes with the first file; joining the
    items gives back `diff_text` exactly."""
    parts = re.split(r"(?m)^(?=diff --git )", diff_text or "")
    if len(parts) > 1 and not parts[0].startswith("diff --git "):
        parts[:2] = [parts[0] + parts[1]]
    return [p for p in parts if p]


CONTEXT_FILE_CAP = 16_000  # chars per file — instructions, not a knowledge base


def context_files_block(settings: dict[str, Any], roots: list[str | None]) -> str:
    """Assemble the harness-injected project instructions.

    Models don't reliably read convention files on their own, so matching
    files (settings['context_files'], comma-separated names/globs) are
    prepended to the spec-writer and coder system prompts — Claude-Code
    style. First match per glob wins; roots are searched in order.
    """
    patterns = [p.strip() for p in (settings.get("context_files") or "").split(",") if p.strip()]
    if not patterns:
        return ""
    sections: list[str] = []
    seen: set[str] = set()
    for pattern in patterns:
        for root in roots:
            if not root:
                continue
            matches = [
                m
                for m in sorted(glob.glob(str(Path(root) / pattern)))
                if Path(m).is_file() and m not in seen
            ]
            if not matches:
                continue
            path = matches[0]
            seen.add(path)
            try:
                text = Path(path).read_text(errors="replace")[:CONTEXT_FILE_CAP]
            except OSError:
                continue
            sections.append(
                f"=== PROJECT INSTRUCTIONS: {Path(path).name} ===\n{text}"
            )
            break  # first root that has the file wins
    return "\n\n".join(sections)


_PROVIDES_RE = re.compile(r"^\s*provides:\s*(.+)$", re.IGNORECASE)


def provides_of(spec: str | None) -> list[str]:
    """The `provides: <thing>` lines of a spec (fenced code blocks ignored)."""
    found: list[str] = []
    in_fence = False
    for line in (spec or "").splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        match = None if in_fence else _PROVIDES_RE.match(line)
        if match and match.group(1).strip():
            found.append(match.group(1).strip())
    return found


def story_payload(story: Story, project_executor: str | None = None) -> dict[str, Any]:
    """Snapshot a Story into a JSON-safe dict (call before session commit).

    `execution` is the *effective* value (override, else the project's
    executor, else internal) — that is what the board renders and branches
    on. The raw override rides along as `execution_override` for edit forms.
    Callers without a project handle (the runner's own pipeline) may omit
    `project_executor`: the runner only ever holds effectively-internal
    stories, so the internal fallback is correct there."""
    from .live import story_live_state

    return {
        "id": story.id,
        "title": story.title,
        "description": story.description,
        "acceptance": story.acceptance,
        "status": story.status,
        "live_at": as_utc_iso(story.live_at) if story.live_at else None,
        "live_state": story_live_state(story),
        "live_version": story.live_version,
        "live_when": story.live_when,
        "live_when_state": story.live_when_state,
        "live_when_since": (
            as_utc_iso(story.live_when_since) if story.live_when_since else None
        ),
        "live_when_by": story.live_when_by.isoformat() if story.live_when_by else None,
        "ask_dropped_at": as_utc_iso(story.ask_dropped_at) if story.ask_dropped_at else None,
        "ask_dropped_reason": story.ask_dropped_reason,
        "merged": story.merged,
        "merged_sha": story.merged_sha,
        "merged_branch": story.merged_branch,
        "approved_sha": story.approved_sha,
        "no_code_reason": story.no_code_reason,
        "discard_reason": story.discard_reason,
        "merged_state": finish.merged_state(story),
        "land_wait": finish.land_wait(story),
        "project_id": story.project_id,
        "epic_id": story.epic_id,
        "promote_of_epic": story.promote_of_epic,
        "depends_on": json.loads(story.depends_on or "[]"),
        "refs": json.loads(story.refs or "[]"),
        "repo_pins": json.loads(story.repo_pins or "{}"),
        "provides": provides_of(story.spec),
        "consumer_story_id": story.consumer_story_id,
        "no_consumer_reason": story.no_consumer_reason,
        "assignee": story.assignee,
        "due": story.due.isoformat() if story.due else None,
        "parent_story_id": story.parent_story_id,
        "model": story.model,
        "skill": story.skill,
        "priority": story.priority or StoryPriority.NORMAL,
        "change_type": story.change_type or StoryChangeType.NORMAL,
        "created_by": story.created_by,
        "filed_by": story.filed_by,
        "schedule_id": story.schedule_id,
        "tier": story.tier,
        "tier_reason": story.tier_reason,
        "tier_decided_by": story.tier_decided_by,
        "proposal_grows": story.proposal_grows,
        "proposal_why": story.proposal_why,
        "proposal_unlocks": (
            json.loads(story.proposal_unlocks) if story.proposal_unlocks is not None else None
        ),
        "execution": effective_execution(story, project_executor),
        "execution_override": story.execution,
        "gate_spec": story.gate_spec or StoryGate.HUMAN,
        "gate_code": story.gate_code or StoryGate.HUMAN,
        "human_rejected": bool(story.human_rejected),
        "kind": story.kind or StoryKind.CODE,
        "claimed_by": story.claimed_by,
        "claimed_at": as_utc_iso(story.claimed_at) if story.claimed_at else None,
        "spec": story.spec,
        "spec_version": story.spec_version,
        "spec_rejects": story.spec_rejects or 0,
        "spec_history": json.loads(story.spec_history or "[]"),
        "base_ref": story.base_ref,
        "max_tool_calls": story.max_tool_calls,
        "proposed_max_tool_calls": story.proposed_max_tool_calls,
        "proposed_max_tool_calls_reason": story.proposed_max_tool_calls_reason,
        "verify_result": json.loads(story.verify_result) if story.verify_result else None,
        "ai_review": story.ai_review,
        "ai_verdict": story.ai_verdict,
        "coder_note": story.coder_note,
        "scope_verdict": story.scope_verdict,
        "scope_verdict_reason": story.scope_verdict_reason,
        "scope_verdict_at": (
            as_utc_iso(story.scope_verdict_at) if story.scope_verdict_at else None
        ),
        "approved_by": story.approved_by,
        "error": story.error,
        "fail_kind": story.fail_kind,
        "waiting_on": story.waiting_on,
        "waiting_question": story.waiting_question,
        "waiting_since": as_utc_iso(story.waiting_since) if story.waiting_since else None,
        "asked_by": story.asked_by,
        "asked_at": story.asked_at.isoformat() if story.asked_at else None,
        "asked_words": story.asked_words,
        "done_when": story.done_when,
        "fulfilled_at": as_utc_iso(story.fulfilled_at) if story.fulfilled_at else None,
        "fulfilled_note": story.fulfilled_note,
        "wait_reason": story.wait_reason,
        "wait_until": as_utc_iso(story.wait_until) if story.wait_until else None,
        "wait_then": story.wait_then,
        "deliberate_fail_count": story.deliberate_fail_count or 0,
        "last_fail_tokens": story.last_fail_tokens,
        # push+PR delivery: the PR facts stamped at approve (None for
        # merge/push-only stories and legacy rows)
        "pr_url": story.pr_url,
        "pr_index": story.pr_index,
        "pushed_sha": story.pushed_sha,
        # in-memory only: working | waiting_tests | waiting_slot | None
        "slot_state": _SLOT_STATE.get(story.id),
        "created_at": as_utc_iso(story.created_at),
        "updated_at": as_utc_iso(story.updated_at),
    }


def cascade_failure(engine: Engine, story_id: str, *, kind: str = "failed") -> None:
    """A failed prerequisite blocks its waiting dependents (status
    `blocked`, never picked up; a retry of the prerequisite restores
    them); stories already in flight keep running (they started with the
    dep done). Processes breadth-first, one session per level, to avoid
    nested transactions."""
    frontier = [story_id]
    seen: set[str] = set()
    while frontier:
        current_id = frontier.pop(0)
        payloads = []
        with session_scope(engine) as db:
            failed = db.get(Story, current_id)
            if failed is None:
                continue
            waiting = db.exec(
                select(Story).where(
                    Story.status.in_([StoryStatus.BACKLOG, StoryStatus.QUEUED]),
                    or_(Story.kind.is_(None), Story.kind != StoryKind.TASK),
                )
            ).all()
            for candidate in waiting:
                if candidate.id in seen:
                    continue
                if current_id not in json.loads(candidate.depends_on or "[]"):
                    continue
                seen.add(candidate.id)
                prev = candidate.status
                candidate.status = StoryStatus.BLOCKED
                # kinds other than "failed" fall outside both auto-resume
                # paths (unblock.resume_target, CASCADE_ERROR_PREFIX)
                candidate.error = f"dependency {kind}: {failed.title}"
                candidate.updated_at = utcnow()
                db.add(candidate)
                record_event(
                    db,
                    candidate.id,
                    "status",
                    {
                        "from": prev,
                        "to": candidate.status,
                        "error": candidate.error,
                        "blocked_on": current_id,
                        "block_kind": kind,
                    },
                )
                if kind != "failed":
                    record_event(
                        db,
                        candidate.id,
                        "note",
                        {
                            "blocked_on": current_id,
                            "block_kind": kind,
                            "reason": candidate.error,
                            "feedback": False,
                        },
                    )
                payloads.append(story_payload(candidate))
                frontier.append(candidate.id)
        for payload in payloads:
            bus.publish("story", {"story": payload})


def is_noop_status(data: dict[str, Any]) -> bool:
    """True for a pure same-status transition: from == to and no keys beyond actor_role."""
    return (
        isinstance(data, dict)
        and data.get("from") == data.get("to")
        and set(data) <= {"from", "to", "actor_role"}
    )


# the most a stage waits for the memory, per read or write
MEMORY_PROMPT_CAP_S = 5.0

_MEMORY_ID_RE = re.compile(r"\bm-[0-9a-f]{12}\b")
# bullets, quotes and brackets before the keyword; backticks are dropped first
_MEMORY_LINE_RE = re.compile(
    r"^[\s>*+\-\u2022\[(]*(?:\d+[.)]\s*)?memory(\s+wrong)?\s*:\s*(.*)$", re.IGNORECASE
)
_MEMORY_WRONG_RE = re.compile(
    r"^[\[(<]*(m-[0-9a-f]{12})\b[\])>]*[\s:,;.\u2013\u2014-]*(.*)$"
)


def parse_memory_lines(text: str | None) -> tuple[list[str], dict[str, str]]:
    """(cited ids, {wrong id: why}) from the `memory:` and `memory wrong:` lines."""
    cited: dict[str, None] = {}
    wrong: dict[str, str] = {}
    for line in (text or "").splitlines():
        found = _MEMORY_LINE_RE.match(line.replace("`", ""))
        if not found:
            continue
        is_wrong, rest = found.groups()
        if not is_wrong:
            cited.update(dict.fromkeys(_MEMORY_ID_RE.findall(rest)))
        elif named := _MEMORY_WRONG_RE.match(rest.strip()):
            wrong.setdefault(named[1], named[2].strip(" ])"))
    return list(cited), wrong


def record_event(db: Session, story_id: str, kind: str, data: dict[str, Any]) -> None:
    if kind == "status" and is_noop_status(data):
        return  # a pure same-status transition carries no information
    db.add(StoryEvent(story_id=story_id, kind=kind, data=json.dumps(data)))


# ---- machine-checked gates ---------------------------------------------


@dataclass(frozen=True)
class GateCheck:
    """One machine check behind an `auto` gate: name, verdict, why."""

    name: str
    passed: bool
    detail: str = ""


def _regen_rules(raw: str | None) -> list[tuple[str, str]]:
    """Parse a project's regenerate_on_conflict JSON into (glob, command)
    pairs; bad stored data reads as no rules, never raises."""
    try:
        rules = json.loads(raw or "[]")
        return [
            (str(r["glob"]).strip(), str(r["command"]).strip())
            for r in rules
            if str(r["glob"]).strip() and str(r["command"]).strip()
        ]
    except (ValueError, TypeError, KeyError):
        log.warning("regenerate_on_conflict is not valid JSON; ignoring it")
        return []


def _glob_list(raw: str | None) -> list[str]:
    """Split a comma-separated glob list into cleaned entries."""
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def glob_matches_any(path: str, globs: list[str]) -> bool:
    """fnmatch-style match of a repo-relative path against glob entries.

    A pattern also matches when it names a DIRECTORY prefix: `backend/`
    matches `backend/app/runner.py` (a trailing slash reads as 'everything
    below'), and `backend` matches `backend/app/runner.py` too, so entries
    behave the way a human types them."""
    if not path or not globs:
        return False
    normalized = path.replace("\\", "/").lstrip("/")
    for pattern in globs:
        p = pattern.replace("\\", "/").rstrip("/")
        if not p:
            continue
        if fnmatch(normalized, p) or fnmatch(normalized, f"{p}/*"):
            return True
    return False


def _diff_line_counts(diff_text: str) -> tuple[int, int]:
    """(added, removed) line counts from a unified diff (excluding +++/---)."""
    added = removed = 0
    for line in diff_text.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return added, removed


def _diff_changed_paths(diff_text: str) -> list[str]:
    """Repo-relative paths a unified diff touches (renames count on both
    sides — each named path is a changed path for the glob checks)."""
    paths: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            rest = line[len("diff --git ") :]
            _, _, b_side = rest.partition(" b/")
            candidates = [side.strip() for side in rest.split(" b/") if side.strip()]
            # strip the leading "a/" from the first side
            cleaned = []
            for candidate in candidates:
                if candidate.startswith("a/"):
                    candidate = candidate[2:]
                cleaned.append(candidate.strip("\"'"))
            paths.extend(cleaned)
        elif line.startswith("--- ") or line.startswith("+++ "):
            side = line[4:].strip()
            if side and side != "/dev/null" and not side.startswith(
                ("a/", "b/")
            ):
                paths.append(side.strip("\"'"))
    return list(dict.fromkeys(paths))


def evaluate_spec_gate(
    *,
    ai_verdict: str | None,
    human_rejected: bool,
) -> list[GateCheck]:
    """The spec gate's machine checks. Runs only where the story's resolved
    gate is `auto` and an approving AI spec review would otherwise park the
    story at the human gate."""
    checks = [
        GateCheck(
            name="ai_spec_review_approved",
            passed=ai_verdict == "approved",
            detail=f"AI spec review verdict: {ai_verdict or 'none'}",
        ),
        GateCheck(
            name="no_human_rejection",
            passed=not human_rejected,
            detail="a human rejected this story at some gate"
            if human_rejected
            else "no human rejection recorded",
        ),
    ]
    return checks


def evaluate_code_gate(
    *,
    ai_verdict: str | None,
    verify: dict[str, Any] | None,
    diff_text: str,
    human_rejected: bool,
    protected_globs: str | None,
    frozen_globs: str | None,
    auto_max_diff_lines: int,
    scope_verdict: str | None,
) -> list[GateCheck]:
    """The code gate's machine checks. `verify` is the story's parsed
    verify_result; an unconfigured verify (None) passes by design."""
    paths = _diff_changed_paths(diff_text)
    protected = _glob_list(protected_globs)
    frozen = _glob_list(frozen_globs)
    hit_protected = [p for p in paths if glob_matches_any(p, protected)]
    hit_frozen = [p for p in paths if glob_matches_any(p, frozen)]
    verify_failed = bool(verify) and verify.get("applicable") is not False and not verify.get(
        "passed", True
    )
    added, removed = _diff_line_counts(diff_text)
    total = added + removed
    cap = int(auto_max_diff_lines or 0)
    return [
        GateCheck(
            name="verify_green",
            passed=not verify_failed,
            detail=(
                f"verify failed after {verify.get('attempts')} attempt(s)"
                + (f" ({verify['mismatch']})" if verify.get("mismatch") else "")
                if verify_failed
                else "verify green"
                if verify
                else "no verify configured (passes)"
            ),
        ),
        GateCheck(
            name="ai_code_review_approved",
            passed=ai_verdict == "approved",
            detail=f"AI code review verdict: {ai_verdict or 'none'}",
        ),
        GateCheck(
            name="no_protected_paths",
            passed=not hit_protected,
            detail=(
                "diff touches protected paths: " + ", ".join(hit_protected[:8])
                if hit_protected
                else "no protected path touched"
            ),
        ),
        GateCheck(
            name="no_frozen_paths",
            passed=not hit_frozen,
            detail=(
                "diff touches frozen paths: " + ", ".join(hit_frozen[:8])
                if hit_frozen
                else "no frozen path touched"
            ),
        ),
        GateCheck(
            name="diff_within_max",
            passed=(cap <= 0) or (total <= cap),
            detail=f"diff is {total} lines (+{added}/-{removed}); cap {cap}",
        ),
        # the auto gate is an agent approval: only an in_scope diff passes
        GateCheck(
            name="scope_in_scope",
            passed=scope_verdict == SCOPE_IN,
            detail=f"diff scope verdict: {scope_verdict or 'none'}",
        ),
        GateCheck(
            name="no_human_rejection",
            passed=not human_rejected,
            detail="a human rejected this story at some gate"
            if human_rejected
            else "no human rejection recorded",
        ),
    ]


def gate_checks_payload(gate: str, checks: list[GateCheck]) -> dict[str, Any]:
    """The `gate_auto` event payload: every check with its verdict."""
    return {
        "gate": gate,
        "checks": [
            {"name": c.name, "passed": c.passed, "detail": c.detail} for c in checks
        ],
        "approved": all(c.passed for c in checks),
    }


def gate_note_body(gate: str, checks: list[GateCheck]) -> str:
    """The StoryNote body written when an auto gate parks a story: names the
    failed checks so the human at the gate sees why, verbatim check names
    (the acceptance tests match on them)."""
    failed = [c for c in checks if not c.passed]
    names = ", ".join(c.name for c in failed) or "none"
    lines = [
        f"auto {gate} gate held the story at the human gate:",
        f"failed checks: {names}",
    ]
    for check in failed:
        if check.detail:
            lines.append(f"- {check.name}: {check.detail}")
    return redact_secrets("\n".join(lines)).strip()


def _gate_project(db: Session, story: Story) -> Project | None:
    """The story's project, if any — gate checks read its glob lists."""
    if story.project_id is None:
        return None
    return db.get(Project, story.project_id)


def _write_gate_note(db: Session, story: Story, gate: str, checks: list[GateCheck]) -> None:
    """Persist the parking note (author fubala, redacted, capped)."""
    body = gate_note_body(gate, checks)
    if body:
        db.add(
            StoryNote(story_id=story.id, body=body[:8192], author="fubala")
        )


def _story_project_root_for_diff(db: Session, story: Story) -> str | None:
    """The git root the story's worktree lives in, for the diff the gate
    checks read (same resolution as _run_code_review)."""
    settings_root = load_settings(db.get_bind()).get("project_root")
    if story.project_id:
        project = db.get(Project, story.project_id)
        if project is not None and project.root:
            return project.root
    return settings_root


def _evaluate_and_record(
    db: Session,
    story: Story,
    gate: str,
    checks: list[GateCheck],
) -> bool:
    """Record the gate_auto event, write the parking note when any check
    failed, and return whether the gate passed."""
    payload = gate_checks_payload(gate, checks)
    record_event(db, story.id, "gate_auto", payload)
    if not payload["approved"]:
        _write_gate_note(db, story, gate, checks)
    return payload["approved"]



def _artefact_note_writer(runner: StoryRunner, story_id: str) -> Callable[[list[str]], None]:
    """Callback for workspaces.commit's artefact guard (runner-side).

    Writes an append-only `StoryNote` (author "fubala") naming what the
    guard unstaged, redacted + capped like every other note body, so the
    human at the gate sees WHY a build tree is absent from the diff and
    the next coder/spec round can pick it up as feedback. Never raises:
    workspaces.commit already swallows callback errors, but a broken DB
    write must not take the commit down with it."""
    def _write(paths: list[str]) -> None:
        body = redact_secrets(artefact_note_body(paths)).strip()
        if not body:
            return
        try:
            with session_scope(runner.engine) as db:
                db.add(StoryNote(story_id=story_id, body=body[:8192], author="fubala"))
                record_event(
                    db,
                    story_id,
                    "note",
                    {"author": "fubala", "preview": body[:120], "artefact_guard": True},
                )
                bus.publish(
                    "story_log",
                    {"story_id": story_id, "text": f"[coder] {body[:200]}\n"},
                )
        except Exception:  # noqa: BLE001 — the commit has already happened
            log.exception("artefact warning note for %s failed", story_id)

    return _write


def _headless_artifact_path(story_id: str, name: str) -> Path:
    """`<data>/headless/<story>/<name>`, the directory created."""
    directory = data_dir_for_artifacts() / "headless" / headless_exec._safe(story_id)
    directory.mkdir(parents=True, exist_ok=True)
    return directory / name


def _story_base_ref(runner: StoryRunner, story_id: str) -> str | None:
    """The story's pinned base_ref from the DB (workspaces.commit's guard
    keeps every artefact path tracked there)."""
    with Session(runner.engine) as db:
        story = db.get(Story, story_id)
        return story.base_ref if story is not None else None


# ---- run transparency: activity + budget events ------------------------
#
# One StoryEvent row per round / tool call / tool result. Volume is bounded
# by max_tool_calls (default 12), previews are capped so SQLite rows stay
# tiny, and the same payloads ride the bus as `story_progress` for the live
# activity feed and budget meters.

ACTIVITY_PREVIEW = 80  # chars of tool arguments kept in the DB
TOOL_RESULT_CAP = 20_000  # mirrors the cap applied to role:tool messages


def tool_call_activity(name: str, arguments: str) -> dict[str, Any]:
    """Persistable description of a tool call (name + short arg preview)."""
    preview = arguments
    if len(preview) > ACTIVITY_PREVIEW:
        preview = preview[: ACTIVITY_PREVIEW - 1] + "…"
    data: dict = {"name": name, "args": preview}
    try:
        parsed = json.loads(arguments)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        for key in ("path", "command", "query", "story_id"):
            value = parsed.get(key)
            if isinstance(value, str) and value:
                data[key] = value[:ACTIVITY_PREVIEW]
    return data


def tool_result_activity(result: str) -> dict[str, Any]:
    """ok / error / truncated — display-only heuristic, never gates anything."""
    try:
        parsed = json.loads(result)
    except (TypeError, ValueError):
        parsed = None
    status = "ok"
    if isinstance(parsed, dict) and "error" in parsed:
        status = "error"
    elif len(result) > TOOL_RESULT_CAP:
        status = "truncated"
    data = {"status": status, "chars": len(result)}
    if isinstance(parsed, dict):
        error = parsed.get("error")
        if isinstance(error, str) and error:
            data["error"] = error[:ACTIVITY_PREVIEW]
    return data


def config_data_dir() -> Path:
    """The app's data dir: the SQLite file's parent, so artifacts follow the
    database (tmp DBs in tests, the volume in the pod)."""
    from .config import get_settings

    return Path(get_settings().database_path).parent


def data_dir_for_artifacts() -> Path:
    """Artifact root for kept headless transcripts (see config_data_dir)."""
    return config_data_dir()


def publish_activity(
    engine: Engine, story_id: str, kind: str, data: dict[str, Any]
) -> None:
    """Persist an activity event and fan the same payload out over SSE."""
    with session_scope(engine) as db:
        record_event(db, story_id, kind, data)
    bus.publish("story_progress", {"story_id": story_id, "kind": kind, "data": data})


def activity_tool_span_hooks(
    engine: Engine,
    story_id: str,
    tools_timeout_s: float,
    verify_timeout_s: float,
) -> tuple[Callable[[str, str, str], None], Callable[[str], None]]:
    """(on_tool_start, on_tool_end): tool_started / tool_finished events so the
    board can show a running tool call with its elapsed time."""

    def start(call_id: str, name: str, arguments: str) -> None:
        timeout = verify_timeout_s if name in ("run_verify", "run_tests") else tools_timeout_s
        publish_activity(
            engine,
            story_id,
            "tool_started",
            {
                **tool_call_activity(name, arguments),
                "call_id": call_id,
                "started_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                "timeout_s": timeout,
            },
        )

    def end(call_id: str) -> None:
        publish_activity(engine, story_id, "tool_finished", {"call_id": call_id})

    return start, end


ACTIVITY_KINDS = ("round", "tool_call", "tool_result")


def parse_verdict(
    review: str, *, allow_incomplete: bool = False
) -> tuple[str | None, str | None]:
    """Extract the verdict line the ai_reviewer prompt demands.

    Returns (verdict, reason): verdict is "approved" | "rejected" | None when
    no parsable verdict was found. None is NOT an approval: the code-review
    path gets one corrective retry and then lands at the human gate rejected;
    only the spec review treats it as fail-open (the human gate decides).
    `CHANGES REQUESTED` is "rejected" (`REJECTED` stays an alias). Only with
    `allow_incomplete` (the code review) does `INCOMPLETE` parse, to
    "incomplete"; the spec and conflict reviews never see a third value.
    """
    for raw in reversed([line.strip() for line in review.strip().splitlines() if line.strip()]):
        upper = raw.upper()
        if not upper.startswith("VERDICT:"):
            continue
        body = raw[len("VERDICT:") :].strip()
        if body.upper().startswith("APPROVED"):
            return "approved", None
        for word in ("CHANGES REQUESTED", "REJECTED"):
            if body.upper().startswith(word):
                reason = body[len(word) :].lstrip("-: ").strip() or None
                return "rejected", reason
        if allow_incomplete and body.upper().startswith("INCOMPLETE"):
            reason = body[len("INCOMPLETE") :].lstrip("-: ").strip() or None
            return "incomplete", reason
    return None, None


SCOPE_VERDICT_FORMAT = f"SCOPE_VERDICT: <{'|'.join(SCOPE_VERDICTS)}> - <reason>"
_SCOPE_VERDICT_RE = re.compile(
    rf"^SCOPE_VERDICT:\s*({'|'.join(SCOPE_VERDICTS)})\s*-\s*(\S.*)$", re.IGNORECASE
)


def parse_scope_verdict(text: str) -> tuple[str | None, str | None]:
    """Extract the last `SCOPE_VERDICT:` line of a code review.

    Returns (verdict, reason), or (None, None) when no line matches: the
    keyword is case-insensitive and a non-empty reason is required.
    """
    for raw in reversed([line.strip() for line in (text or "").splitlines()]):
        m = _SCOPE_VERDICT_RE.match(raw)
        if m:
            return m.group(1).lower(), m.group(2).strip()
    return None, None


def _first_failure_line(output: str) -> str:
    """Pick the most telling line from a failed verify output for the note.

    Prefers the first pytest-style FAILED/ERROR line, falls back to the last
    non-empty output line, and is truncated so the note stays one readable
    line. Never returns an empty string.
    """
    lines = [ln.strip() for ln in (output or "").splitlines() if ln.strip()]
    chosen = next(
        (ln for ln in lines if "memory cap exceeded" in ln),
        None,
    ) or next(
        (ln for ln in lines if "FAILED" in ln.upper() or "ERROR" in ln.upper()),
        (lines[-1] if lines else ""),
    )
    chosen = chosen.strip()
    if len(chosen) > 200:
        chosen = chosen[:197] + "..."
    return chosen or "verify failed with no output"


def _land_project(db: Session, story: Story) -> Project | None:
    """The project whose pr_* settings opened (and can update) this PR."""
    if story.project_id is None:
        return None
    return db.get(Project, story.project_id)


def _landing_publish(
    db: Session, story: Story, _prev: str | None, data: dict[str, Any]
) -> None:
    """Commit a landing transition, then publish it (commit first — the
    phantom-status rule from routers/stories._commit_and_publish).

    `data["from"]` carries the previous status; the extra `_prev` argument
    is accepted (and ignored) because the call sites read better passing
    it positionally next to the payload."""
    record_event(db, story.id, "status", data)
    story.updated_at = utcnow()
    db.add(story)
    if story.status != StoryStatus.LANDING and story.project_id is not None:
        # the land-lock holder left `landing`: the next story may take its turn
        project = db.get(Project, story.project_id)
        if project is not None and project.land_lock_story_id == story.id:
            project.land_lock_story_id = None
            project.land_lock_at = None
            db.add(project)
    # every landing path that sets DONE passes through here
    resumed = (
        unblock.resume_blocked_dependents(db, story)
        if story.status == StoryStatus.DONE
        else []
    )
    if story.status == StoryStatus.DONE:
        post_merge.mark_pending(db, story)
    promoted = promote.on_story_done(db, story) if story.status == StoryStatus.DONE else None
    has_target = story.status == StoryStatus.DONE and bool(
        story_target_branch(db, story)
    )
    db.commit()
    promote.delete_branch(db, promoted)
    if story.status == StoryStatus.DONE and not has_target:
        review_trigger.mark_dirty(story.project_id)
    payload = story_payload(story)
    bus.publish("story", {"story": payload})
    unblock.publish(resumed)


_MERGE_ANSWER_RE = re.compile(
    r"merge API returned (\d{3})[^\n]*\n"
    r"(?:(?:\S+Z[ \t]+)?merge failed:[^\n]*\n)?"
    r"(?:\S+Z[ \t]+)?(\{[^\n]*)"
)


def _merge_refusal(output: str) -> str | None:
    """The forge's message of the last refused merge a land job printed."""
    refusal = None
    for code, body in _MERGE_ANSWER_RE.findall(output):
        if code.startswith("2"):
            continue
        try:
            message = json.loads(body).get("message")
        except ValueError:
            continue
        if message:
            refusal = str(message)
    return refusal


def _land_infra_retry(
    db: Session,
    story: Story,
    project: Project,
    token: str,
    head_sha: str,
    description: str | None,
    now: datetime,
) -> bool:
    """On a failed PR-lane status, rerun the land once when the job log shows
    a CI pod timeout; at the cap bounce with a "CI pod timeout" reason.
    True when handled; False leaves today's bounce to the caller."""
    from .forge import ForgeUnsupported, forge_for

    forge = forge_for(project)
    try:
        logs, run_id = forge.failed_job_logs_with_run(
            project.pr_api_base, project.pr_repo, token, str(head_sha)
        )
    except (ForgeUnsupported, forge_errors.PullRequestError):
        return False
    if not logs or run_id is None:
        return False
    from . import train as train_module

    # the job says why its merge was refused: no rerun can change that answer
    refusal = _merge_refusal(train_module._output_lines(logs))
    if not refusal and train_module._classify_ci_failure(description or "", logs) != "infra":
        return False
    n = _land_infra_attempts(story.land_state)
    prev = story.status
    if refusal or n >= PR_LAND_INFRA_RETRY_CAP:
        story.status = StoryStatus.HUMAN_REVIEW
        story.error = (
            f"land failed: merge refused: {redact_secrets(refusal)}"
            if refusal
            else f"land failed: CI pod timeout (infra retry cap {PR_LAND_INFRA_RETRY_CAP} "
            f"reached): {description or 'CI status failure'}"
        )
        story.land_state = None
        _landing_publish(
            db,
            story,
            prev,
            {
                "from": prev,
                "to": StoryStatus.HUMAN_REVIEW,
                "landing": True,
                "error": story.error,
                "pr_index": story.pr_index,
                "pr_url": story.pr_url,
            },
        )
        return True
    try:
        forge.rerun_workflow_run(project.pr_api_base, project.pr_repo, token, run_id)
    except (ForgeUnsupported, forge_errors.PullRequestError):
        return False
    n += 1
    story.error = None
    story.land_state = _land_infra_stamp(n, str(head_sha), now)
    record_event(
        db,
        story.id,
        "note",
        {
            "delivery": "push",
            "infra_retry": True,
            "attempt": n,
            "cap": PR_LAND_INFRA_RETRY_CAP,
            "run_id": run_id,
            "reason": (
                f"CI pod timeout, rerunning land (attempt {n}/{PR_LAND_INFRA_RETRY_CAP})"
            ),
            "pr_index": story.pr_index,
            "pr_url": story.pr_url,
        },
    )
    _landing_publish(
        db,
        story,
        prev,
        {
            "from": prev,
            "to": story.status,
            "landing": True,
            "infra_retry": True,
            "attempt": n,
            "pr_index": story.pr_index,
            "pr_url": story.pr_url,
        },
    )
    return True


def _land_budget_used(
    db: Session, story: Story, error_prefix: str, flag: str
) -> None:
    """Return a story whose re-land budget is used to human review."""
    prev = story.status
    story.status = StoryStatus.HUMAN_REVIEW
    story.error = (
        f"{error_prefix}; {story.land_other_merges} other merges during its attempts"
    )
    story.land_state = None
    _landing_publish(
        db,
        story,
        prev,
        {
            "from": prev,
            "to": StoryStatus.HUMAN_REVIEW,
            "landing": True,
            "error": story.error,
            flag: True,
            "other_merges": story.land_other_merges,
            "pr_index": story.pr_index,
            "pr_url": story.pr_url,
        },
    )


def _land_race_detected(
    project: Project,
    token: str,
    head_sha: Any,
    info: dict,
    fallback_base: str | None = None,
) -> tuple[bool, str | None]:
    """Is this failed CI verdict a land race (main moved after a green suite)?

    Returns (race detected, the base branch's head): the _land_behind answer
    of condition 3, so the caller books the budget without a second lookup.
    Every miss is (False, None).

    Three conditions, ALL required (a miss on any is "not a race" and the
    story takes today's bounce — the safe default):
      1. the head sha's full status list carries a FAILED entry whose
         context ends with the land-job context suffix;
      2. the same list carries a SUCCESS whose description holds the
         marker the land job stamps on its green merge-result run;
      3. the PR is provably behind its base: the merge base of base...head
         differs from the base branch's own head (the PR payload's
         merge_base, else the compare API's). Unprovable (no base ref,
         unknown branch, lookup error) is NOT behind.

    Costs two extra GETs, and only ever runs on an already-failed land
    status — never on the happy path.
    """
    from .forge import ForgeUnsupported, forge_for

    if not head_sha:
        log.debug("land race: no head sha to inspect for story base %s", project.id)
        return False, None
    try:
        entries = forge_for(project).all_statuses(
            project.pr_api_base, project.pr_repo, token, str(head_sha)
        )
    except ForgeUnsupported:
        return False, None
    except forge_errors.PullRequestError as e:
        log.debug("land race: status list unreadable for %s: %s", head_sha, e)
        return False, None
    land_failed = any(
        str(entry.get("context") or "").endswith(LAND_CONTEXT_SUFFIX)
        and entry.get("status") == "failure"
        for entry in entries
    )
    green_suite = any(
        entry.get("status") == "success"
        and LAND_RACE_MARKER in str(entry.get("description") or "")
        for entry in entries
    )
    if not (land_failed and green_suite):
        log.debug(
            "land race: signature absent on %s (land context failed=%s, "
            "green marker=%s)",
            head_sha,
            land_failed,
            green_suite,
        )
        return False, None
    behind, base_head = _land_behind(project, token, head_sha, info, fallback_base)
    return (behind, base_head) if behind else (False, None)


def _land_behind(
    project: Project,
    token: str,
    head_sha: Any,
    info: dict,
    fallback_base: str | None = None,
) -> tuple[bool, str | None]:
    """(is the PR provably behind its base, the base branch's head).

    Behind means the merge base of base...head differs from the base branch's
    own head (the PR payload's merge_base, else the compare API's).
    Unprovable (no head, no base ref, unknown branch, lookup error) is NOT
    behind; the base head is None when it could not be read."""
    from .forge import ForgeUnsupported, forge_for

    base_ref = info.get("base_ref") or fallback_base or project.pr_base_branch
    if not head_sha or not base_ref:
        log.debug("land race: no head sha or base ref to compare")
        return False, None
    try:
        base_head = forge_for(project).branch_head(
            project.pr_api_base, project.pr_repo, token, str(base_ref)
        )
        if not base_head:
            log.debug("land race: base branch %s has no known head", base_ref)
            return False, None
        # the PR payload carries merge_base on real Gitea; the compare payload
        # probably does not, so it is only the fallback
        merge_base = info.get("merge_base") or forge_for(project).compare_merge_base(
            project.pr_api_base, project.pr_repo, token, str(base_ref), str(head_sha)
        )
    except (ForgeUnsupported, forge_errors.PullRequestError) as e:
        # a forge that cannot answer proves nothing
        log.debug("land race: behind proof failed for %s: %s", base_ref, e)
        return False, None
    behind = bool(merge_base) and merge_base != base_head
    if not behind:
        log.debug(
            "land race: %s not behind %s (merge base %s, base head %s)",
            head_sha,
            base_ref,
            merge_base,
            base_head,
        )
    return behind, base_head


def _land_refused_behind(
    merge_err: Any,
    project: Project,
    token: str,
    head_sha: Any,
    info: dict,
    fallback_base: str | None = None,
) -> bool:
    """Is this merge refusal the forge saying "the head is behind the base"?

    Another story merged first: never a reason for the human gate. Only a
    405/409 qualifies, with the forge's own words or the behind proof."""
    if merge_err.http_status not in (405, 409):
        return False
    if "behind the base branch" in (merge_err.body or "").lower():
        return True
    return _land_behind(project, token, head_sha, info, fallback_base)[0]


def _merge_conflict_verdict(merge_err: Any, info: dict) -> bool:
    """A merge refused as a conflict by a forge that reports no mergeable flag.

    Gitea types every 409 as a conflict error (a changed head sha too), so a
    forge that reports a bool keeps its two-poll verdict."""

    return (
        isinstance(merge_err, forge_errors.PullRequestConflictError)
        and info.get("mergeable") is None
    )


def _land_conflict_gate(db: Session, story: Story, extra: dict | None = None) -> None:
    """The conflict gate: a conflict round, else HUMAN_REVIEW."""
    if start_conflict_round(db, story, [], []):
        return
    prev = story.status
    story.status = StoryStatus.HUMAN_REVIEW
    story.error = "land failed: merge conflict"
    story.land_state = None
    _landing_publish(
        db,
        story,
        prev,
        {
            "from": prev,
            "to": StoryStatus.HUMAN_REVIEW,
            "landing": True,
            "error": story.error,
            **(extra or {}),
            "pr_index": story.pr_index,
            "pr_url": story.pr_url,
        },
    )


def _land_paused(db: Session, project: Project, story: Story, now: datetime) -> bool:
    """True while a red post-merge run holds the project's landing.

    The story keeps its status and land_state; it gets one note per pause
    (keyed by paused_at). Checked before _land_turn so a paused story never
    takes the land lock."""
    if not project.landing_paused:
        return False
    paused_at = project.landing_paused_at.isoformat() if project.landing_paused_at else None
    for event in db.exec(
        select(StoryEvent).where(
            StoryEvent.story_id == story.id, StoryEvent.kind == "note"
        )
    ).all():
        if '"land_paused"' in (event.data or "") and json.loads(event.data or "{}").get(
            "paused_at"
        ) == paused_at:
            break
    else:
        record_event(
            db,
            story.id,
            "note",
            {
                "land_paused": True,
                "reason": project.landing_pause_reason,
                "paused_at": paused_at,
            },
        )
    story.updated_at = now
    db.add(story)
    db.commit()
    return True


def _landing_held(db: Session, story: Story) -> bool:
    """True when a paused merge-delivery project holds this story's landing
    (the 409 condition in `_land_executed_story`); writes the one note."""
    project = _gate_project(db, story)
    if (
        project is None
        or not project.landing_paused
        or (project.delivery or ProjectDelivery.MERGE) == ProjectDelivery.PUSH
    ):
        return False
    return _land_paused(db, project, story, utcnow())


def _land_turn(db: Session, project: Project, story: Story, now: datetime) -> bool:
    """Take the project's land lock for `story`, or report that another
    story holds it.

    The lock is row state (projects.land_lock_*), so a restart keeps the
    order. A holder counts only while it is a plain landing story of this
    project (no train, no conflict round) and the lock is younger than
    LAND_LOCK_MAX_HOLD; anything else is taken over without a release. A
    waiting story keeps its land_state and gets one note per holder."""
    holder_id = project.land_lock_story_id
    held_at = project.land_lock_at
    if held_at is not None and held_at.tzinfo is None:
        held_at = held_at.replace(tzinfo=UTC)  # SQLite round trips lose tzinfo
    holder = (
        db.get(Story, holder_id) if holder_id and holder_id != story.id else None
    )
    if (
        holder is not None
        and holder.status == StoryStatus.LANDING
        and holder.project_id == project.id
        and holder.train_batch_id is None
        and not (holder.land_state or "").startswith(CONFLICT_ROUND_PREFIX)
        and held_at is not None
        and (now - held_at).total_seconds() < LAND_LOCK_MAX_HOLD
    ):
        for event in db.exec(
            select(StoryEvent).where(
                StoryEvent.story_id == story.id, StoryEvent.kind == "note"
            )
        ).all():
            if '"land_wait"' in (event.data or "") and holder.id in (event.data or ""):
                break
        else:
            record_event(
                db, story.id, "note", {"land_wait": True, "holder": holder.id}
            )
            db.commit()
        return False
    project.land_lock_story_id = story.id
    project.land_lock_at = now
    db.add(project)
    db.commit()
    return True


def _land_budget(story: Story, behind: bool, base_head: str | None) -> bool:
    """Book one re-land on the story row; True when another merge caused it.

    A re-land is free (no attempt spent) when the PR is provably behind a
    base head this story has not re-landed against yet: another story's
    merge moved main. Each free re-land needs a newly observed base head, so
    a stale payload cannot loop. An unreadable base head is not a merge."""
    if not (story.land_state or "").startswith((_LAND_RACE, _LAND_GREEN_UNMERGED)):
        # a fresh landing: evidence from an earlier one does not count
        story.land_base_sha = None
        story.land_other_merges = 0
    if story.land_other_merges is None:
        # a row from before the count existed: NULL reads as 0
        story.land_other_merges = 0
    other_merged = behind and bool(base_head) and base_head != story.land_base_sha
    if other_merged:
        story.land_other_merges = (story.land_other_merges or 0) + 1
    if base_head:
        story.land_base_sha = base_head
    return other_merged


MAX_CONFLICT_ROUNDS = 2
# a round older than this (from its persisted pending note) is parked
CONFLICT_ROUND_DEADLINE_S = 3600
# after Fubala's verify starts: the verify timeout plus this (AI review, re-land)
CONFLICT_ROUND_VERIFY_GRACE_S = 900
# the old head's CI run: test and land job, 60 min each
CONFLICT_ROUND_RUN_WAIT_CAP_S = 7200
CONFLICT_ROUND_RUN_WAIT_POLL_S = 30
# one AI review per conflict round: about 2 x 6k input tokens (the resolution
# delta and the story diff, the latter truncated to the cap) plus 2k output,
# under about 16k tokens. A larger resolution always parks.
CONFLICT_REVIEW_MAX_OUTPUT_TOKENS = 2048
CONFLICT_REVIEW_MAX_DIFF_CHARS = 24000
CONFLICT_ROUND_PREFIX = "conflict_round:"


def _human_code_approver(db: Session, story_id: str) -> str | None:
    """Who approved the story's code, when a human did: the newest `status`
    event with `approved_by` and no `execute`/`kind` key (spec-gate events
    carry those), skipping the conflict round's own approval. None when that
    approver is automatic ("auto ...") or no such event exists."""
    rows = db.exec(
        select(StoryEvent)
        .where(StoryEvent.story_id == story_id, StoryEvent.kind == "status")
        .order_by(StoryEvent.id.desc())
    ).all()
    for row in rows:
        try:
            data = json.loads(row.data or "{}")
        except ValueError:
            continue
        if not isinstance(data, dict) or "execute" in data or "kind" in data:
            continue
        by = data.get("approved_by")
        if not by or by == "auto (conflict round)":
            continue
        return None if str(by).startswith("auto") else str(by)
    return None


def _conflict_round_notes(db: Session, story_id: str) -> list[dict[str, Any]]:
    """The story's finished conflict rounds: its `note` events carrying
    `conflict_round: true`, oldest first. The event log is the counter."""
    rows = db.exec(
        select(StoryEvent)
        .where(StoryEvent.story_id == story_id, StoryEvent.kind == "note")
        .order_by(StoryEvent.id)
    ).all()
    notes: list[dict[str, Any]] = []
    for row in rows:
        try:
            data = json.loads(row.data or "{}")
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("conflict_round") is True:
            notes.append(data)
    return notes


def _take_in_subject(story_id: str, target: str | None) -> str:
    return f"story {story_id}: merge {target or 'main'}"


def _conflict_round_prompt(
    title: str, rest: list[str], excerpts: list[str], base: str, verify_command: str = ""
) -> str:
    never = f"never run the full suite (`{verify_command}`)" if verify_command else (
        "never run the full suite"
    )
    return "\n".join(
        [
            "=== MERGE CONFLICT RESOLUTION REQUEST ===",
            f"# Story: {title}",
            "",
            f"Current {base} was merged into this worktree after an approved land",
            "conflict. Both sides are in the conflict markers below (ours is",
            f"this story, theirs is {base}). These paths have conflict markers:",
            "",
            "\n".join(f"- {p}" for p in rest),
            "",
            "\n\n".join(excerpts),
            "",
            "Keep both changes, touch nothing else:",
            "1. Edit each listed file, removing ALL `<<<<<<<`/`=======`/`>>>>>>>`",
            "   markers and keeping the code of both sides.",
            "2. Run `git add <path>` for each resolved file.",
            "3. Do not edit, add or delete any other file.",
            "",
            "Testing: run only the tests of the conflicting files listed above and the",
            "tests that import them (find them with grep); " + never + ".",
            "Fubala runs the full verify after you finish.",
            "",
            "Finish with a short statement of what you resolved.",
        ]
    )


def _execute_conflict_prompt(title: str, paths: list[str], excerpts: str, base: str) -> str:
    return "\n".join(
        [
            "=== MERGE CONFLICT RESOLUTION REQUEST ===",
            f"# Story: {title}",
            "",
            f"Current {base} was merged into this worktree and git could not",
            "reconcile it with your changes. The following paths still have",
            "conflict markers:",
            "",
            "\n".join(f"- {p}" for p in paths),
            "",
            excerpts,
            "",
            "Resolve every conflict:",
            "1. Edit each listed file, removing ALL `<<<<<<<`/`=======`/`>>>>>>>`",
            "   markers and keeping the code that satisfies the spec.",
            "2. Run `git add <path>` (or the add_path tool) for each resolved file.",
            "3. Do not leave any marker behind; unresolved files block this story.",
            "",
            "Finish with a short statement of what you resolved.",
        ]
    )


def _conflict_review_prompts(
    title: str, story_diff: str, delta: str, base: str, files: list[str] | None = None
) -> tuple[str, str]:
    system_prompt = (
        "You review a merge conflict resolution. A story's approved diff was "
        f"re-applied on top of a newer {base}. Answer three questions: are both "
        "sides kept, is nothing from either side dropped, is nothing new added? "
        "End with exactly one line: `VERDICT: APPROVED` or "
        "`VERDICT: REJECTED - <reason>`."
    )
    # redact before the cut, so a secret is never split
    story_diff = redact_secrets(story_diff)
    if len(story_diff) > CONFLICT_REVIEW_MAX_DIFF_CHARS:
        story_diff = story_diff[:CONFLICT_REVIEW_MAX_DIFF_CHARS] + "\n[... truncated ...]"
    resolution = (
        ["```diff", redact_secrets(delta), "```"]
        if delta
        else ["Empty: the automatic merge was committed unchanged."]
    )
    user_prompt = "\n".join(
        [
            f"# Story: {title}",
            "",
            f"Conflicting files: {', '.join(files or []) or '(unknown)'}",
            "",
            "## Approved diff (the story's own change to the conflicting files)",
            "```diff",
            story_diff,
            "```",
            "",
            f"## Committed resolution (against the automatic merge with {base})",
            "Removed conflict markers show both sides.",
            *resolution,
        ]
    )
    return system_prompt, user_prompt


def _conflict_hunks(wt: Path, path: str, cap: int = 4000) -> str:
    """The conflicted hunks of `path` (markers plus both sides), capped."""
    try:
        lines = (wt / path).read_text(errors="replace").splitlines()
    except OSError:
        return ""
    hunks: list[str] = []
    inside = False
    for line in lines:
        if line.startswith(workspaces.CONFLICT_START):
            inside = True
        if inside:
            hunks.append(line)
        if inside and line.startswith(workspaces.CONFLICT_END):
            inside = False
            hunks.append("")
    text = "\n".join(hunks).strip()
    return text[:cap] + ("\n[... truncated ...]" if len(text) > cap else "")


def _pending_conflict_note(db: Session, story_id: str) -> dict[str, Any]:
    """The newest `conflict_round_pending` note (files, landed ids) of a story."""
    rows = db.exec(
        select(StoryEvent)
        .where(StoryEvent.story_id == story_id, StoryEvent.kind == "note")
        .order_by(StoryEvent.id.desc())
    ).all()
    for row in rows:
        try:
            data = json.loads(row.data or "{}")
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("conflict_round_pending"):
            return data
    return {}


def _conflict_verify_retried(db: Session, story_id: str) -> bool:
    """True when a `conflict_round_verify_retry` note is newer than the
    pending note (the one timeout retry of this round is spent)."""
    rows = db.exec(
        select(StoryEvent)
        .where(StoryEvent.story_id == story_id, StoryEvent.kind == "note")
        .order_by(StoryEvent.id.desc())
    ).all()
    for row in rows:
        try:
            data = json.loads(row.data or "{}")
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        if data.get("conflict_round_pending"):
            return False
        if data.get("conflict_round_verify_retry"):
            return True
    return False


def _conflict_round_value(db: Session, story_id: str, key: str) -> Any:
    """The newest `key` of the round's notes (newer than the pending note)."""
    rows = db.exec(
        select(StoryEvent)
        .where(StoryEvent.story_id == story_id, StoryEvent.kind == "note")
        .order_by(StoryEvent.id.desc())
    ).all()
    for row in rows:
        try:
            data = json.loads(row.data or "{}")
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        if data.get("conflict_round_pending"):
            break
        if data.get(key):
            return data[key]
    return None


def _conflict_verify_scope(
    conflicted: bool,
    paths: list[str],
    test_command: str,
    prior_verify: Any,
    wt: Path,
) -> tuple[str, list[str]]:
    """("touched", tests) when the resolution touched only test files and the
    story's own full verify was green; else ("full", [])."""
    if not (conflicted and paths and test_command):
        return "full", []
    if not all(review_evidence.is_test_file(p) for p in paths):
        return "full", []
    if not isinstance(prior_verify, dict) or not prior_verify.get("passed"):
        return "full", []
    if "conflict_round" in prior_verify and prior_verify.get("scope") != "full":
        return "full", []
    selected = review_evidence.select_tests(test_command, list(paths), wt)
    return ("touched", selected) if selected else ("full", [])


def _conflict_round_phase(db: Session, story_id: str) -> dict[str, Any]:
    """Where the story's pending conflict round is: `started` (the pending
    note's time, None without one) and the newest phase marker newer than it
    (`marker`: the note's data, None while the coder part runs) and the
    coder-done marker's `coder_elapsed_s`, and the round's recorded start
    head (`start_head`, None before it is recorded)."""
    rows = db.exec(
        select(StoryEvent)
        .where(StoryEvent.story_id == story_id, StoryEvent.kind == "note")
        .order_by(StoryEvent.id.desc())
    ).all()
    marker: dict[str, Any] | None = None
    marker_at: datetime | None = None
    coder_s = 0
    start_head: str | None = None
    for row in rows:
        try:
            data = json.loads(row.data or "{}")
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        if data.get("conflict_round_pending"):
            started = row.created_at
            if started.tzinfo is None:
                started = started.replace(tzinfo=UTC)
            return {
                "started": started,
                "marker": marker,
                "marker_at": marker_at,
                "coder_elapsed_s": coder_s,
                "start_head": start_head,
            }
        start_head = start_head or data.get("conflict_round_start_head")
        if data.get("conflict_round_coder_done") and not coder_s:
            coder_s = int(data.get("coder_elapsed_s") or 0)
        if marker is None and (
            data.get("conflict_round_coder_done")
            or data.get("conflict_round_verify_started")
            or data.get("conflict_round_pod_wait")
            or data.get("conflict_round_pod_preparing")
            or data.get("conflict_round_pod_ready")
            or data.get("conflict_round_run_wait")
        ):
            marker = data
            marker_at = row.created_at
            if marker_at.tzinfo is None:
                marker_at = marker_at.replace(tzinfo=UTC)
    return {
        "started": None,
        "marker": None,
        "marker_at": None,
        "coder_elapsed_s": 0,
        "start_head": None,
    }


def _conflict_note_text(
    files: list[str], landed_ids: list[str], mode: str, park_reason: str | None
) -> str:
    """The one-per-round note; a parked round puts its reason where a
    successful one says "re-landing"."""
    return (
        f"conflict with {', '.join(files) or '(unknown files)'} after "
        f"{', '.join(landed_ids) or '(unknown)'}; resolved automatically ({mode}) -> "
        + (park_reason or "re-landing")
    )


def start_conflict_round(
    db: Session, story: Story, files: list[str], landed_ids: list[str]
) -> bool:
    """A landing story hit a land conflict: start an automatic conflict round.

    True: the story stays in LANDING with `land_state = conflict_round:<n>`
    (train / PR fields cleared, like a bounce) and the runner picks it up.
    False: the limit is reached; a note lists the earlier rounds and the
    caller parks the story as it always did."""
    done = _conflict_round_notes(db, story.id)
    if len(done) >= MAX_CONFLICT_ROUNDS:
        history = "; ".join(
            f"round {n.get('round') or i}: {n.get('reason') or ''}"
            for i, n in enumerate(done, 1)
        )
        record_event(
            db,
            story.id,
            "note",
            {
                "reason": f"no more automatic conflict rounds ({len(done)} used): {history}",
                "by": "fubala",
            },
        )
        return False
    rnd = len(done) + 1
    story.land_state = f"{CONFLICT_ROUND_PREFIX}{rnd}"
    story.train_batch_id = None
    story.pr_index = None
    story.pr_url = None
    record_event(
        db,
        story.id,
        "note",
        {"conflict_round_pending": rnd, "files": files, "landed_ids": landed_ids},
    )
    story.updated_at = utcnow()
    db.add(story)
    db.commit()
    bus.publish("story", {"story": story_payload(story)})
    return True


def _land_policy_expired_stamp(land_state: str | None) -> tuple[str, str, datetime] | None:
    """(evaluation id, target head, first seen) from a
    "land_policy_expired:<evaluation_id>:<target_head>:<ISO>" stamp."""
    if not land_state or not land_state.startswith(_LAND_POLICY_EXPIRED + ":"):
        return None
    parts = land_state.split(":", 3)
    if len(parts) != 4:
        return None
    try:
        return parts[1], parts[2], datetime.fromisoformat(parts[3].replace("Z", "+00:00"))
    except ValueError:
        return None


def _policy_requeued(
    db: Session, story_id: str, pr_index: Any, evaluation_id: str, target_head: str
) -> bool:
    events = db.exec(
        select(StoryEvent).where(StoryEvent.story_id == story_id, StoryEvent.kind == "note")
    ).all()
    for event in events:
        try:
            data = json.loads(event.data or "{}")
        except ValueError:
            continue
        if (
            isinstance(data, dict)
            and data.get("policy_requeued")
            and data.get("pr_index") == pr_index
            and data.get("evaluation_id") == evaluation_id
            and data.get("target_head") == target_head
        ):
            return True
    return False


def _land_requeue_expired_policy(
    db: Session,
    story: Story,
    project: Project,
    token: str,
    head_sha: Any,
    info: dict,
    now: datetime,
) -> bool:
    """A pending PR whose blocking build policy expired (main moved, no build
    running): press 'Queue' once per (PR, evaluation, target head) after the
    dwell. Returns True when this poll is handled (the caller returns); False
    keeps the plain pending behaviour."""
    from .forge import ForgeUnsupported, forge_for

    forge = forge_for(project)
    try:
        expired = forge.expired_build_policies(
            project.pr_api_base, project.pr_repo, token, str(head_sha)
        )
    except ForgeUnsupported:
        return False
    except forge_errors.PullRequestError as e:
        log.warning("expired policy lookup for story %s failed: %s", story.id, e)
        return False
    if not expired or not info.get("base_ref"):
        return False
    first = expired[0]
    eval_id = str(first["evaluation_id"])
    name = str(first.get("policy_name") or "policy")
    try:
        target_head = forge.branch_head(
            project.pr_api_base, project.pr_repo, token, str(info["base_ref"])
        )
    except forge_errors.PullRequestError as e:
        log.warning("target head lookup for story %s failed: %s", story.id, e)
        return True
    if not target_head:
        return True
    target_head = str(target_head)
    stamp = _land_policy_expired_stamp(story.land_state)
    if stamp is None or stamp[0] != eval_id or stamp[1] != target_head:
        story.land_state = f"{_LAND_POLICY_EXPIRED}:{eval_id}:{target_head}:{as_utc_iso(now)}"
        story.updated_at = now
        db.add(story)
        db.commit()
        return True
    if (now - stamp[2]).total_seconds() < LAND_GREEN_UNMERGED_MIN_DWELL:
        story.updated_at = now
        db.add(story)
        db.commit()
        return True
    if _policy_requeued(db, story.id, story.pr_index, eval_id, target_head):
        story.updated_at = now
        db.add(story)
        db.commit()
        return True
    try:
        forge.requeue_policy_evaluation(
            project.pr_api_base, project.pr_repo, token, eval_id
        )
    except forge_errors.PullRequestError as e:
        m = re.search(r"returned (\d{3})\b", str(e))
        log.warning(
            "policy re-queue for story %s failed (%s)", story.id, m.group(1) if m else "no response"
        )
        prev = story.status
        story.status = StoryStatus.HUMAN_REVIEW
        story.error = (
            f"land failed: build policy '{name}' expired on PR {story.pr_index} "
            f"(evaluation {eval_id}): press Queue on the PR or give the PAT "
            "Build: read & execute"
        )
        story.land_state = None
        record_event(
            db,
            story.id,
            "note",
            {
                "policy_requeue_failed": True,
                "policy_name": name,
                "evaluation_id": eval_id,
                "http_status": int(m.group(1)) if m else None,
                "pr_index": story.pr_index,
                "pr_url": story.pr_url,
            },
        )
        _landing_publish(
            db,
            story,
            prev,
            {
                "from": prev,
                "to": StoryStatus.HUMAN_REVIEW,
                "landing": True,
                "error": story.error,
                "pr_index": story.pr_index,
                "pr_url": story.pr_url,
            },
        )
        return True
    record_event(
        db,
        story.id,
        "note",
        {
            "policy_requeued": True,
            "policy_name": name,
            "evaluation_id": eval_id,
            "target_head": target_head,
            "pr_index": story.pr_index,
            "pr_url": story.pr_url,
        },
    )
    story.updated_at = now
    db.add(story)
    db.commit()
    return True


def _watch_one_landing(db: Session, story: Story) -> None:
    """Advance one story in `landing` from its Gitea PR state.

    merged -> done (error cleared, checked FIRST — a merge outranks every
    other signal, including a stale CI verdict on a sha the branch update
    replaced). closed-without-merge -> back to the human gate. mergeable
    False on two consecutive polls -> merge conflict at the gate (Gitea
    computes mergeable async; one False is never a verdict). A failed
    combined commit status on the PR's CURRENT head sha (fallback
    pushed_sha) -> gate with the status description. Anything else leaves
    the story landing.

    A landing re-armed on a red head (land_after stamp) is judged only by
    statuses newer than the stamp while the head is unchanged; with none
    after LAND_GREEN_UNMERGED_MIN_DWELL it goes to the gate.
    """
    from .forge import ForgeUnsupported, forge_for, touches_ci_paths

    project = _land_project(db, story)
    if project is None or not project.pr_api_base or not project.pr_repo:
        # no PR config to poll (a push-only project never lands here, but a
        # project could have been reconfigured mid-flight): park at the gate
        # rather than spin against a Gitea we cannot reach
        prev = story.status
        story.status = StoryStatus.HUMAN_REVIEW
        story.error = "land failed: pull request configuration missing"
        story.land_state = None
        _landing_publish(
            db,
            story,
            prev,
            {
                "from": prev,
                "to": StoryStatus.HUMAN_REVIEW,
                "landing": True,
                "error": story.error,
                "pr_index": story.pr_index,
                "pr_url": story.pr_url,
            },
        )
        return

    try:
        token = forge_errors.read_token(project.pr_token_file or "")
        info = forge_for(project).get_pull(
            project.pr_api_base, project.pr_repo, token, int(story.pr_index)
        )
        # CI is judged on the PR's CURRENT head: retry-land's branch update
        # moves the head, so story.pushed_sha goes stale and a failure left
        # on it (incident f9014e83) would bounce a perfectly good landing.
        # The pushed_sha fallback keeps older Gitea fakes (no `head` in the
        # payload) working.
        head_sha = info.get("head_sha") or story.pushed_sha
        status = (
            forge_for(project).combined_status(
                project.pr_api_base, project.pr_repo, token, str(head_sha)
            )
            if head_sha
            else None
        )
        description = (
            forge_for(project).status_description(
                project.pr_api_base, project.pr_repo, token, str(head_sha)
            )
            if head_sha and status == "failure"
            else None
        )
    except forge_errors.PullRequestError as e:
        # a transient network/HTTP failure must not bounce a story that is
        # landing fine; log it and retry on the next poll
        log.warning("land poll for story %s failed: %s", story.id, e)
        return
    # wall clock, not poll count: see LAND_CONFLICT_MIN_DWELL
    now = utcnow()

    if info.get("merged"):
        _finish_merged_pull(db, project, story, info)
        return

    if info.get("state") == "closed":
        prev = story.status
        story.status = StoryStatus.HUMAN_REVIEW
        story.error = "land failed: pull request closed without merging"
        story.land_state = None
        _landing_publish(
            db,
            story,
            prev,
            {
                "from": prev,
                "to": StoryStatus.HUMAN_REVIEW,
                "landing": True,
                "error": story.error,
                "pr_index": story.pr_index,
                "pr_url": story.pr_url,
            },
        )
        return

    pr_head = info.get("head_sha")
    if pr_head and story.approved_sha and pr_head != story.approved_sha:
        ok, bad = finish.check_commits(db, story, str(pr_head))
        finish.note_commit_check(db, story, ok, bad)
        if ok is None:
            return
        if not ok:
            _park_landing(db, story, finish.extra_commits_error(bad))
            return
    elif pr_head and pr_head == story.approved_sha:
        finish.note_commit_check(db, story, True, [])

    if status == "failure":
        # A merge race (main moved between the green suite and the merge)
        # is recoverable without a human: update the PR branch with main
        # and let the new CI run land it — at most LAND_RACE_MAX_ATTEMPTS
        # times. Every detection miss falls through to today's bounce.
        after = _land_after(story.land_state)
        if after is not None and head_sha == after[0]:
            # the head was red when the landing was re-armed: only a status
            # newer than that is a verdict
            fresh: list[dict] = []
            if after[2] is not None:
                try:
                    fresh = _fresh_statuses(
                        forge_for(project).all_statuses(
                            project.pr_api_base, project.pr_repo, token, str(head_sha)
                        ),
                        after[2],
                    )
                except forge_errors.PullRequestError as e:
                    log.warning("land poll for story %s failed: %s", story.id, e)
                    return
            states = [(str(e.get("status") or e.get("state") or ""), e) for e in fresh]
            red = [e for state, e in states if state in ("failure", "error")]
            if red:
                description = max(red, key=_status_key).get("description")
            elif (
                any(state == "pending" for state, _ in states)
                or (now - after[1]).total_seconds() < LAND_GREEN_UNMERGED_MIN_DWELL
            ):
                story.updated_at = now
                db.add(story)
                db.commit()
                return
            else:
                prev = story.status
                story.status = StoryStatus.HUMAN_REVIEW
                story.error = (
                    f"land failed: no new CI result on {head_sha} since the approve"
                )
                story.land_state = None
                _landing_publish(
                    db,
                    story,
                    prev,
                    {
                        "from": prev,
                        "to": StoryStatus.HUMAN_REVIEW,
                        "landing": True,
                        "error": story.error,
                        "pr_index": story.pr_index,
                        "pr_url": story.pr_url,
                    },
                )
                return
        infra_stamp = _land_infra_stale(story.land_state)
        if (
            infra_stamp is not None
            and head_sha == infra_stamp[0]
            and (now - infra_stamp[1]).total_seconds() < LAND_GREEN_UNMERGED_MIN_DWELL
        ):
            # the rerun keeps the sha and the old failure is still showing
            story.updated_at = now
            db.add(story)
            db.commit()
            return
        attempts = _land_race_attempts(story.land_state)
        stale = _land_race_stale(story.land_state)
        if stale is not None and head_sha == stale[0]:
            # the failed status is from before our branch update: not a
            # verdict. Wait for the head to move; if it never does, the
            # update did nothing and a human has to look.
            if (now - stale[1]).total_seconds() < LAND_GREEN_UNMERGED_MIN_DWELL:
                story.updated_at = now
                db.add(story)
                db.commit()
                return
            prev = story.status
            story.status = StoryStatus.HUMAN_REVIEW
            story.error = (
                f"land failed: {story_target_branch(db, story) or 'main'} moved during land; "
                "branch update did not move the PR head"
            )
            story.land_state = None
            _landing_publish(
                db,
                story,
                prev,
                {
                    "from": prev,
                    "to": StoryStatus.HUMAN_REVIEW,
                    "landing": True,
                    "error": story.error,
                    "re_land_race": True,
                    "pr_index": story.pr_index,
                    "pr_url": story.pr_url,
                },
            )
            return
        behind, base_head = _land_race_detected(
            project, token, head_sha, info, story_target_branch(db, story)
        )
        if behind:
            # one re-land at a time per project, oldest first
            if _land_paused(db, project, story, now) or not _land_turn(
                db, project, story, now
            ):
                return
            other_merged = _land_budget(story, behind, base_head)
            if not other_merged and attempts >= LAND_RACE_MAX_ATTEMPTS:
                _land_budget_used(
                    db,
                    story,
                    f"land failed: {story_target_branch(db, story) or 'main'} moved during land "
                    f"({LAND_RACE_MAX_ATTEMPTS} re-land attempts used)",
                    "re_land_race",
                )
                return
            # a re-land another merge caused spends no attempt
            race = attempts if other_merged else attempts + 1
            local_outcome = None
            try:
                local_outcome = _update_branch_or_local_merge(db, story, project, token)
            except ForgeUnsupported as e:
                _note_update_branch_unsupported(db, story, e)
                return
            except LandParked:
                return
            except forge_errors.PullRequestError as e:
                # the update can race a just-merged PR: re-read the PR
                # (the retry-land pattern) — merged means done, not failure
                post = None
                try:
                    post = forge_for(project).get_pull(
                        project.pr_api_base, project.pr_repo, token,
                        int(story.pr_index),
                    )
                except forge_errors.PullRequestError:
                    post = None
                if post is not None and post.get("merged"):
                    _finish_merged_pull(
                        db, project, story, post, extra={"re_land_race": True}
                    )
                    return
                # anything else parks the story at the gate with the real
                # update error — same shape as a non-race failure
                prev = story.status
                story.status = StoryStatus.HUMAN_REVIEW
                story.error = f"land failed: {e}"
                story.land_state = None
                _landing_publish(
                    db,
                    story,
                    prev,
                    {
                        "from": prev,
                        "to": StoryStatus.HUMAN_REVIEW,
                        "landing": True,
                        "error": story.error,
                        "re_land_race": True,
                        "pr_index": story.pr_index,
                        "pr_url": story.pr_url,
                    },
                )
                return
            if local_outcome == "conflict":
                _land_conflict_gate(db, story, {"re_land_race": True})
                return
            # update accepted: the story stays landing, the counter advances
            # and the new CI run on the moved head decides the outcome
            prev = story.status
            story.land_state = _land_race_stamp(race, str(head_sha), now)
            record_event(
                db,
                story.id,
                "note",
                {
                    "delivery": "push",
                    "re_land_race": True,
                    "attempt": race,
                    **({"other_merge": True} if other_merged else {}),
                    "reason": (
                        f"{story_target_branch(db, story) or 'main'} moved during land, relanding "
                        f"(attempt {race}/{LAND_RACE_MAX_ATTEMPTS})"
                    ),
                    "pr_index": story.pr_index,
                    "pr_url": story.pr_url,
                },
            )
            _landing_publish(
                db,
                story,
                prev,
                {
                    "from": prev,
                    "to": story.status,
                    "landing": True,
                    "re_land_race": True,
                    "attempt": race,
                    "pr_index": story.pr_index,
                    "pr_url": story.pr_url,
                },
            )
            return
        if head_sha and _land_infra_retry(db, story, project, token, head_sha, description, now):
            return
        prev = story.status
        story.status = StoryStatus.HUMAN_REVIEW
        story.error = f"land failed: {description or 'CI status failure'}"
        story.land_state = None
        _landing_publish(
            db,
            story,
            prev,
            {
                "from": prev,
                "to": StoryStatus.HUMAN_REVIEW,
                "landing": True,
                "error": story.error,
                "pr_index": story.pr_index,
                "pr_url": story.pr_url,
            },
        )
        return

    if status == "success":
        # Green suite on the head sha but the PR is still open: the land
        # job posts its race-marker success BEFORE the merge POST, so a
        # refused merge (405/409) leaves exactly this signature (incident
        # run 3053 / PR 70, parked in `landing` for 7h). Dwell first —
        # the human merge of a green PR may still be in flight — then act
        # on the PR's changed files.
        ci_paths: tuple[str, ...] = ()
        land_job_off_ok = False
        try:
            forge = forge_for(project)
            land_job_off_ok = forge.supports_land_job_off
            ci_paths = forge.ci_paths()
            files = forge.pull_files(
                project.pr_api_base,
                project.pr_repo,
                token,
                int(story.pr_index),
            )
        except ForgeUnsupported:
            files = []
        except forge_errors.PullRequestError as e:
            # same hygiene as the poll itself: a blip must not bounce the
            # story, the next sweep re-reads the files
            log.warning("land poll file list for story %s failed: %s", story.id, e)
            return
        touches_ci = touches_ci_paths(files, ci_paths)
        stale = _land_race_stale(story.land_state)
        refused_note: dict | None = None
        behind_refusal = False
        stale_merge = bool(
            stale is not None
            and head_sha
            and stale[0] != head_sha
            and info.get("mergeable") is not False
            and not touches_ci
        )
        # land_job off (forge supports it): the repo has no CI land job to wait for, so
        # a green, mergeable PR merges at once; a behind one skips the dwell
        fast_merge = False
        skip_dwell = False
        if (
            project.land_job is False
            and land_job_off_ok
            and not touches_ci
            and head_sha
        ):
            mergeable = info.get("mergeable")
            if mergeable is None:
                # Gitea computes mergeable async after a push: wait, once-noted
                if not _land_waiting_note_exists(db, story.id, head_sha):
                    record_event(
                        db,
                        story.id,
                        "note",
                        {
                            "delivery": "push",
                            "land_waiting_mergeable": True,
                            "head_sha": head_sha,
                            "pr_index": story.pr_index,
                            "pr_url": story.pr_url,
                        },
                    )
                    story.updated_at = now
                    db.add(story)
                    db.commit()
                return
            if mergeable is True:
                behind, _base = _land_behind(
                    project, token, head_sha, info, story_target_branch(db, story)
                )
                if behind:
                    skip_dwell = True
                else:
                    fast_merge = True
        fast_merge = fast_merge and not stale_merge
        # flags the stale path has always emitted vs the land_job=false path
        tag: dict = {"land_job": False} if fast_merge else {"re_land_green": True}
        if stale_merge or fast_merge:
            # green on the head our own branch update produced: merge it
            # now, pinned to that sha, instead of burning another re-land
            # (a project without a land job never merges on its own)
            # one landing at a time per project: no merge POST while waiting
            if _land_paused(db, project, story, now) or not _land_turn(
                db, project, story, now
            ):
                return
            refused_note = _land_merge_outcome(
                db, story, project, token, str(head_sha), info, tag, fast_merge
            )
            if refused_note is None:
                return
            behind_refusal = True

        seen = _land_green_unmerged_since(story.land_state)
        if seen is None and not (behind_refusal or skip_dwell):
            # first observation: stamp the dwell clock, preserving the
            # land-race attempts already spent (one budget per story)
            spent = _land_race_attempts(story.land_state)
            if not (story.land_state or "").startswith(
                (_LAND_RACE, _LAND_GREEN_UNMERGED)
            ):
                # a fresh landing: evidence from an earlier one does not count
                story.land_base_sha = None
                story.land_other_merges = 0
            story.land_state = (
                f"{_LAND_GREEN_UNMERGED}:{spent}:{as_utc_iso(now)}"
            )
            story.updated_at = now
            db.add(story)
            db.commit()
            return
        if touches_ci:
            # A CI PR is green-and-unmerged on purpose: the land job exits
            # 0 "waiting for coordinator" and a human merges it. No stamp
            # drives a re-land here — after the dwell, ONE note explains
            # the wait (idempotent: never re-noted on later polls).
            if (
                now - seen
            ).total_seconds() >= LAND_GREEN_UNMERGED_MIN_DWELL and not _ci_pr_note_exists(
                db, story.id
            ):
                record_event(
                    db,
                    story.id,
                    "note",
                    {
                        "delivery": "push",
                        "ci_pr_green": True,
                        "reason": _CI_PR_NOTE,
                        "pr_index": story.pr_index,
                        "pr_url": story.pr_url,
                    },
                )
                story.updated_at = now
                db.add(story)
                db.commit()
            return
        if (
            not (behind_refusal or skip_dwell)
            and (now - seen).total_seconds() < LAND_GREEN_UNMERGED_MIN_DWELL
        ):
            # still inside the dwell: the merge may still land on its own
            story.updated_at = now
            db.add(story)
            db.commit()
            return
        # dwell elapsed: re-land through the existing branch-update path,
        # sharing the land-race budget; past the budget, the human gate
        # one re-land at a time per project, oldest first
        if _land_paused(db, project, story, now) or not _land_turn(
                db, project, story, now
            ):
            return
        attempts = (
            _land_race_attempts(story.land_state)
            if behind_refusal
            else _land_green_unmerged_attempts(story.land_state)
        )
        if behind_refusal:
            record_event(db, story.id, "note", refused_note)
        behind, base_head = _land_behind(
            project, token, head_sha, info, story_target_branch(db, story)
        )
        other_merged = _land_budget(story, behind, base_head)
        if not other_merged and attempts >= LAND_RACE_MAX_ATTEMPTS:
            _land_budget_used(
                db,
                story,
                "land failed: land run green but the PR stayed unmerged "
                f"after {LAND_RACE_MAX_ATTEMPTS} re-land attempts",
                "re_land_green",
            )
            return
        # a re-land another merge caused spends no attempt
        race = attempts if other_merged else attempts + 1
        unsupported = False
        update_err: forge_errors.PullRequestError | None = None
        local_outcome = None
        try:
            local_outcome = _update_branch_or_local_merge(
                db, story, project, token, local=bool(behind)
            )
        except ForgeUnsupported:
            # no branch update on this forge: go straight to the merge
            unsupported = True
        except LandParked:
            return
        except forge_errors.PullRequestError as e:
            update_err = e
        if update_err is not None:
            e = update_err
            # the update can race a just-merged PR: re-read it — merged
            # means done, everything else parks at the gate with the error
            post = None
            try:
                post = forge_for(project).get_pull(
                    project.pr_api_base, project.pr_repo, token,
                    int(story.pr_index),
                )
            except forge_errors.PullRequestError:
                post = None
            if post is not None and post.get("merged"):
                _finish_merged_pull(db, project, story, post, extra={"re_land_green": True})
                return
        refusal: dict = {}
        if unsupported or isinstance(update_err, forge_errors.PullRequestUpToDateError):
            e = update_err or "PR is not mergeable or has no head sha"
            if info.get("mergeable") is not False and head_sha:
                # the head is already current and carries the green status
                # (or the forge cannot update branches): merge it ourselves,
                # pinned to that sha
                if not _may_merge(db, story, str(head_sha)):
                    return
                try:
                    forge_for(project).merge_pull(
                        project.pr_api_base,
                        project.pr_repo,
                        token,
                        int(story.pr_index),
                        str(head_sha),
                    )
                except forge_errors.PullRequestError as merge_err:
                    e = merge_err
                    refusal = {
                        "merge_refused": True,
                        "http_status": merge_err.http_status,
                        "body": merge_err.body,
                    }
                    if _land_refused_behind(
                        merge_err,
                        project,
                        token,
                        head_sha,
                        info,
                        story_target_branch(db, story),
                    ):
                        # behind the base after all (main moved between the
                        # update and the merge): not a verdict. Keep the
                        # refusal note and update once more; this poll
                        # already took the turn and booked the budget.
                        record_event(
                            db,
                            story.id,
                            "note",
                            {
                                "delivery": "push",
                                "re_land_green": True,
                                **refusal,
                                "error": f"land failed: {merge_err}",
                                "pr_index": story.pr_index,
                                "pr_url": story.pr_url,
                            },
                        )
                        refusal = {}
                        update_err = None
                        if unsupported:
                            # no branch update on this forge: merge the base
                            # locally (the new head restarts CI)
                            local_outcome = None
                            try:
                                local_outcome = _land_local_merge(
                                    db, story, project, token
                                )
                            except LandParked:
                                return
                            except forge_errors.PullRequestError as again:
                                update_err = again
                            if update_err is not None or local_outcome in (
                                "merged",
                                "conflict",
                            ):
                                unsupported = False
                        else:
                            try:
                                forge_for(project).update_branch(
                                    project.pr_api_base,
                                    project.pr_repo,
                                    token,
                                    int(story.pr_index),
                                )
                            except forge_errors.PullRequestError as again:
                                update_err = again
                        if unsupported or isinstance(
                            update_err, forge_errors.PullRequestUpToDateError
                        ):
                            # still nothing to update: stay landing with the
                            # attempt booked and restart the dwell
                            story.land_state = (
                                f"{_LAND_GREEN_UNMERGED}:{race}:{as_utc_iso(now)}"
                            )
                            story.updated_at = now
                            db.add(story)
                            db.commit()
                            return
                        # any other refused update goes to the gate, as above
                        e = update_err or e
                    elif _merge_conflict_verdict(merge_err, info):
                        record_event(
                            db,
                            story.id,
                            "note",
                            {
                                "delivery": "push",
                                "re_land_green": True,
                                **refusal,
                                "error": f"land failed: {merge_err}",
                                "pr_index": story.pr_index,
                                "pr_url": story.pr_url,
                            },
                        )
                        _land_conflict_gate(db, story)
                        return
                else:
                    prev = story.status
                    story.error = None
                    if unsupported:
                        # completion is asynchronous: stay landing, spend
                        # budget, restart the dwell; the poller moves the
                        # story to done when get_pull reports completed
                        story.land_state = (
                            f"{_LAND_GREEN_UNMERGED}:{race}:{as_utc_iso(now)}"
                        )
                        record_event(
                            db,
                            story.id,
                            "note",
                            {
                                "delivery": "push",
                                "completion_requested": True,
                                "attempt": race,
                                "pr_index": story.pr_index,
                                "pr_url": story.pr_url,
                            },
                        )
                        _landing_publish(
                            db,
                            story,
                            prev,
                            {
                                "from": prev,
                                "to": story.status,
                                "landing": True,
                                "completion_requested": True,
                                "attempt": race,
                                "pr_index": story.pr_index,
                                "pr_url": story.pr_url,
                            },
                        )
                        return
                    flags = {
                        "delivery": "push",
                        "re_land_green": True,
                        "up_to_date": True,
                        "merged": True,
                        "pr_index": story.pr_index,
                        "pr_url": story.pr_url,
                    }
                    _finish_own_merge(
                        db, project, token, story, str(head_sha), flags, dict(flags)
                    )
                    return
        if local_outcome == "conflict":
            _land_conflict_gate(db, story, {"re_land_green": True})
            return
        if update_err is not None or unsupported:
            prev = story.status
            story.status = StoryStatus.HUMAN_REVIEW
            story.error = f"land failed: {e}"
            story.land_state = None
            if refusal:
                record_event(
                    db,
                    story.id,
                    "note",
                    {
                        "delivery": "push",
                        "re_land_green": True,
                        **refusal,
                        "error": story.error,
                        "pr_index": story.pr_index,
                        "pr_url": story.pr_url,
                    },
                )
            _landing_publish(
                db,
                story,
                prev,
                {
                    "from": prev,
                    "to": StoryStatus.HUMAN_REVIEW,
                    "landing": True,
                    "error": story.error,
                    "re_land_green": True,
                    **refusal,
                    "pr_index": story.pr_index,
                    "pr_url": story.pr_url,
                },
            )
            return
        # update accepted: stay landing, the counter advances and the CI
        # run on the moved head decides the outcome
        prev = story.status
        story.land_state = _land_race_stamp(race, str(head_sha), now)
        record_event(
            db,
            story.id,
            "note",
            {
                "delivery": "push",
                "re_land_race": True,
                "re_land_green": True,
                "attempt": race,
                **({"other_merge": True} if other_merged else {}),
                "reason": (
                    "land run green but the PR is not merged "
                    f"(attempt {race}/{LAND_RACE_MAX_ATTEMPTS})"
                ),
                "pr_index": story.pr_index,
                "pr_url": story.pr_url,
            },
        )
        _landing_publish(
            db,
            story,
            prev,
            {
                "from": prev,
                "to": story.status,
                "landing": True,
                "re_land_green": True,
                "attempt": race,
                "pr_index": story.pr_index,
                "pr_url": story.pr_url,
            },
        )
        return

    if info.get("mergeable") is False:
        seen = _land_conflict_since(story.land_state)
        if (
            seen is not None
            and (now - seen).total_seconds() >= LAND_CONFLICT_MIN_DWELL
        ):
            # two consecutive False observations, far enough apart that
            # Gitea had time to compute mergeable: a real conflict
            _land_conflict_gate(db, story)
            return
        # first False (or not yet far enough apart): stamp the run's start
        # and decide on a later poll
        story.land_state = (
            f"{_LAND_CONFLICT}:{as_utc_iso(now)}" if seen is None else story.land_state
        )
        story.updated_at = now
        db.add(story)
        db.commit()
        return

    if status == "pending" and _land_requeue_expired_policy(
        db, story, project, token, head_sha, info, now
    ):
        return

    if story.land_state:
        # only transient stamps are forgotten here; a land-race attempt
        # counter must survive a healthy poll (the race recovery keeps
        # counting across them), so it is never cleared in this branch
        if (
            _land_conflict_since(story.land_state) is not None
            or _land_green_unmerged_since(story.land_state) is not None
            or _land_policy_expired_stamp(story.land_state) is not None
        ):
            story.land_state = None
            story.updated_at = now
            db.add(story)
            db.commit()


_LANDED_DIFF_ERROR = "land failed: merged diff has no overlap with the approved files"


def _last_mismatch_sha(db: Session, story_id: str) -> str | None:
    """The sha of the newest `landed_diff_mismatch` note, None when none."""
    rows = db.exec(
        select(StoryEvent)
        .where(StoryEvent.story_id == story_id, StoryEvent.kind == "note")
        .order_by(StoryEvent.id.desc())
    ).all()
    for row in rows:
        try:
            data = json.loads(row.data or "{}")
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("landed_diff_mismatch"):
            return data.get("sha")
    return None


def _approved_files_note(db: Session, story_id: str) -> list[str] | None:
    """The newest `approved_files` note of a story, None when it has none."""
    rows = db.exec(
        select(StoryEvent)
        .where(StoryEvent.story_id == story_id, StoryEvent.kind == "note")
        .order_by(StoryEvent.id.desc())
    ).all()
    for row in rows:
        try:
            data = json.loads(row.data or "{}")
        except ValueError:
            continue
        if isinstance(data, dict) and "approved_files" in data:
            return [str(f) for f in data["approved_files"] or []]
    return None


def _landed_diff_overlaps(
    db: Session, project: Project, story: Story, merge_sha: str | None
) -> tuple[list[str], list[str]] | None:
    """The approved files and the files the merged PR's diff (merge^1..merge)
    touched, as (approved, landed). None when it cannot be told: no sha, no
    root, no note or a git failure."""
    if not merge_sha or not project.root:
        return None
    approved = _approved_files_note(db, story.id)
    if not approved:
        return None
    try:
        workspaces._git(
            Path(project.root), "fetch", "origin", story_target_branch(db, story) or "main"
        )
        sha = str(merge_sha)
        landed = workspaces.changed_files(project.root, f"{sha}^1", sha).split()
    except workspaces.WorkspaceError:
        return None
    return approved, landed


def _branch_merges_landed_files(
    project: Project, story: Story, merge_sha: str
) -> tuple[list[str], list[str]] | None:
    """(merges, files) the story's branch brought to the target: the
    first-parent merges up to merge_sha whose second parent is an ancestor of
    merge_sha^2 (same branch), and the union of their m^1..m diffs. None when
    git cannot tell (squash/rebase merges have no ^2)."""
    root = Path(project.root)
    sha = str(merge_sha)
    try:
        rng = f"{story.base_ref}..{sha}" if story.base_ref else sha
        cap = () if story.base_ref else ("-n", "200")
        merges = workspaces._git(
            root, "rev-list", "--first-parent", "--merges", *cap, rng
        ).split()
        kept: list[str] = []
        files: set[str] = set()
        for m in merges:
            behind = workspaces._git(
                root, "rev-list", "--count", f"{m}^2", "--not", f"{sha}^2"
            ).strip()
            if behind != "0":
                continue
            kept.append(m)
            files.update(workspaces.changed_files(root, f"{m}^1", m).split())
    except workspaces.WorkspaceError:
        return None
    return kept, sorted(files)


def _note_diff_once(
    db: Session, story_id: str, key: str, sha: str | None, extra: dict | None = None
) -> None:
    """Record the landed-diff note `key` once per (story, merge sha)."""
    rows = db.exec(
        select(StoryEvent.data).where(
            StoryEvent.story_id == story_id, StoryEvent.kind == "note"
        )
    ).all()
    for row in rows:
        try:
            data = json.loads(row or "{}")
        except ValueError:
            continue
        if isinstance(data, dict) and data.get(key) and data.get("sha") == sha:
            return
    record_event(db, story_id, "note", {key: True, "sha": sha, **(extra or {})})


def _park_on_landed_diff(
    db: Session, project: Project, story: Story, sha: str | None, *, proven: bool = True
) -> bool:
    """Called before a merged PR marks the story DONE. True when the merged
    diff shares no file with the approved ones: the story is parked (the
    merge on the target stays; the loss becomes visible), the caller returns.
    The notes that only inform are written for a proven merge."""
    result = _landed_diff_overlaps(db, project, story, sha)
    if result is None:
        if proven:
            _note_diff_once(db, story.id, "landed_diff_unchecked", sha)
        return False
    approved, landed = result
    if set(approved) & set(landed):
        return False
    cumulative = _branch_merges_landed_files(project, story, str(sha))
    if cumulative and set(approved) & set(cumulative[1]):
        if proven:
            _note_diff_once(
                db, story.id, "landed_diff_cumulative", sha, {"merges": cumulative[0]}
            )
        return False
    prev = story.status
    _record_landed(db, story, sha)
    story.status = StoryStatus.HUMAN_REVIEW
    story.error = _LANDED_DIFF_ERROR
    story.land_state = None
    record_event(
        db,
        story.id,
        "note",
        {
            "landed_diff_mismatch": True,
            "sha": sha,
            "approved_files": approved,
            "landed_files": landed,
            "by": "fubala",
        },
    )
    _landing_publish(
        db,
        story,
        prev,
        {
            "from": prev,
            "to": StoryStatus.HUMAN_REVIEW,
            "landing": True,
            "landed_diff_mismatch": True,
            "error": story.error,
        },
    )
    return True


def _record_landed(db: Session, story: Story, sha: str | None) -> None:
    """Remember the commit a reported merge put on main (landed_sha), for the
    landed-diff parking path only; a done story gets it from finish.set_final.

    Epic-branch stories (target_branch) never reach main this way; a missing
    sha stays None."""
    if sha and not story_target_branch(db, story):
        story.landed_sha = str(sha)


def _watch_one_gate_landing(db: Session, story: Story) -> None:
    """Close a gate story out when its PR merged anyway (incident 6a438b3d).

    A story can sit at human_review with a `land failed:` error while its PR
    merges in the background (someone clicked merge in Gitea, or a retry
    landed after all). The landing poller never saw those rows — this
    merged-only check does. Everything else is untouched: a `land failed:`
    story stays at the gate until a human (or retry-land) acts, and stories
    failed for non-PR reasons never carry the marker, so they are never
    even looked up.
    """
    from .forge import forge_for

    project = _land_project(db, story)
    if project is None or not project.pr_api_base or not project.pr_repo:
        return
    try:
        token = forge_errors.read_token(project.pr_token_file or "")
        info = forge_for(project).get_pull(
            project.pr_api_base, project.pr_repo, token, int(story.pr_index)
        )
    except forge_errors.PullRequestError as e:
        log.warning("gate land poll for story %s failed: %s", story.id, e)
        return
    if not info.get("merged"):
        return
    if (
        story.error == _LANDED_DIFF_ERROR
        and _last_mismatch_sha(db, story.id) == info.get("merge_commit_sha")
    ):
        return  # already recorded for this merge: no timer loop
    _finish_merged_pull(db, project, story, info)


def _finish_merged_pull(
    db: Session,
    project: Project,
    story: Story,
    info: dict,
    *,
    extra: dict | None = None,
    note: dict | None = None,
) -> bool:
    """A story's PR is merged: park on a landed-diff mismatch or finish DONE
    on a proof. An unproven landing story waits or parks, any other is left
    alone.

    Returns True when the story went to DONE."""
    proof = finish.prove_pr(
        db, story, info.get("merge_commit_sha"), info.get("head_sha")
    )
    if proof.ok is not None and _park_on_landed_diff(
        db, project, story, info.get("merge_commit_sha"), proven=proof.ok
    ):
        return False
    prev = story.status
    if not finish.set_final(db, story, StoryStatus.DONE, proof=proof):
        if story.status == StoryStatus.LANDING:
            _settle_unproven(db, story, proof)
        return False
    story.error = None
    story.land_state = None
    if note is not None:
        record_event(db, story.id, "note", note)
    _landing_publish(
        db,
        story,
        prev,
        {
            "from": prev,
            "to": StoryStatus.DONE,
            "landing": True,
            "merged": True,
            "pr_index": story.pr_index,
            "pr_url": story.pr_url,
            **(extra or {}),
        },
    )
    return True


# ---- reconcile: a failed story whose branch actually merged ----------------

# A push+PR failure note event carries this delivery marker; the reconcile
# sweep reads it to prove the failure happened in the LANDING step (not in the
# coder/verify phases, whose failures must never reconcile to done).
_PUSH_DELIVERY = "push"


def _landing_failure_proven(db: Session, story: Story) -> bool:
    """Was this failed story's failure a LANDING failure (push / PR)?

    Provenance gate for the reconcile sweep. True when ANY of:
      - the story carries a pull request (pr_index) — only the landing step
        opens one;
      - story.error starts `land failed:` — the land poller's / retry-land's
        failure prefix;
      - the story's LATEST `delivery: "push"` note event carries an error
        (the _approve_push failure branch writes exactly that shape).
    A coder/verify failure ("coder produced no changes", a failing verify
    command) matches none of these, so it never reconciles.
    """
    if story.pr_index is not None:
        return True
    error = (story.error or "").strip()
    if error.startswith("land failed:"):
        return True
    latest = db.exec(
        select(StoryEvent)
        .where(StoryEvent.story_id == story.id, StoryEvent.kind == "note")
        .order_by(StoryEvent.id.desc())
    ).first()
    if latest is not None:
        try:
            data = json.loads(latest.data or "{}")
        except ValueError:
            data = {}
        if isinstance(data, dict) and data.get("delivery") == _PUSH_DELIVERY:
            if data.get("error"):
                return True
    return False


def _reconcile_one_failed(db: Session, story: Story) -> None:
    """Self-heal a failed push+PR story whose branch is already in the target.

    Landing is the only step that pushes a branch and opens a PR, so a FAILED
    story from that step whose head is contained in the target base was
    actually landed — the failure was an artefact (the transient blip that
    killed the approve, a PR merged by hand right after the status flipped).
    Flip it to done, clear the error and name the merge commit in an event.

    Conservative by construction: every condition below must hold, and
    anything unknowable (no sha, a deleted branch, a 404 compare, a project
    that no longer carries PR config, an external/merge-mode story) means
    SKIP — the story stays failed for a human to look at. Never raises into
    the sweep: failures are logged here, never status-flipping.
    """
    from .forge import forge_for

    project = _land_project(db, story)
    if project is None or project.delivery != ProjectDelivery.PUSH:
        return
    # a complete PR config is required to ask Gitea anything at all
    pr_fields = (project.pr_api_base, project.pr_repo, project.pr_base_branch)
    if not all(pr_fields) or not project.pr_token_file:
        return
    if not _landing_failure_proven(db, story):
        return
    try:
        token = forge_errors.read_token(project.pr_token_file or "")
    except forge_errors.PullRequestError as e:
        log.info("reconcile: token read failed for story %s: %s", story.id, e)
        return

    branch = f"fubala/{story.id}"
    head = story.pushed_sha or None
    try:
        if head is None:
            # fallback for old rows whose pushed_sha was never persisted
            head = forge_for(project).branch_head(
                project.pr_api_base, project.pr_repo, token, branch
            )
            if head is None:
                return
        elif forge_for(project).branch_head(
            project.pr_api_base, project.pr_repo, token, branch
        ) is None:
            # (a)-hardening: pushed_sha alone can name a branch the remote no
            # longer has (hand-deleted after a merge, or a hand-edited row).
            # Without the branch there is nothing to compare, so this is
            # "cannot prove" — skip, exactly like the fallback path above.
            return
    except forge_errors.PullRequestError as e:
        log.info(
            "reconcile: branch head lookup failed for story %s: %s", story.id, e
        )
        return
    if not story.base_ref or head == story.base_ref:
        # (a) the story must have produced at least one commit — a branch
        # whose head IS the fork point carries no work at all
        return

    try:
        contained, merge_sha = forge_for(project).branch_merged(
            project.pr_api_base,
            project.pr_repo,
            token,
            head,
            story_target_branch(db, story) or project.pr_base_branch,
            pr_index=story.pr_index,
        )
    except forge_errors.PullRequestError as e:
        log.info(
            "reconcile: compare failed for story %s: %s", story.id, e
        )
        return
    if not contained:
        return
    proof = finish.prove_pr(db, story, merge_sha, head)
    if proof.ok is not True:
        return  # unproven: stays failed for a human

    # The verdict above was computed from a row snapshot that may be seconds
    # old: the Gitea probes are network I/O, and an operator retry, a
    # re-approve or a direct row edit (tests stage failure shapes that way)
    # can land between the sweep's SELECT and this flip — the verdict then
    # rides facts that no longer hold. Re-read the row (ending the open read
    # transaction first: SQLite's WAL would otherwise serve the refresh the
    # SAME snapshot) and require the story to be exactly the one the verdict
    # was computed for; anything moved means "not my story anymore" — skip
    # and let the next sweep, which sees the fresh row, decide.
    seen = (story.status, story.pushed_sha, story.base_ref, story.pr_index)
    try:
        db.commit()
        db.refresh(story)
    except Exception:  # noqa: BLE001 — a deleted row is "not mine" too
        log.info("reconcile: story %s vanished under the sweep — skip", story.id)
        return
    if (
        story.status,
        story.pushed_sha,
        story.base_ref,
        story.pr_index,
    ) != seen or story.status != StoryStatus.FAILED:
        log.info("reconcile: story %s changed under the sweep — skip", story.id)
        return
    # a moved pushed_sha would make `contained` a verdict about a head the
    # row no longer names; base_ref moving would break the fork-point proof
    if story.pushed_sha != head:
        log.info("reconcile: story %s grew a different head — skip", story.id)
        return

    # the work provably landed: done, error cleared, merge commit named
    story.pushed_sha = head
    prev = story.status
    finish.set_final(db, story, StoryStatus.DONE, proof=proof)
    story.error = None
    story.land_state = None
    record_event(
        db,
        story.id,
        "land_reconciled",
        {
            "from": prev,
            "to": StoryStatus.DONE,
            "merge_sha": merge_sha,
            "pushed_sha": head,
            "base_ref": story.base_ref,
            "pr_index": story.pr_index,
            "pr_url": story.pr_url,
            "reconciled": True,
        },
    )
    story.updated_at = utcnow()
    db.add(story)
    resumed = unblock.resume_blocked_dependents(db, story)
    post_merge.mark_pending(db, story)
    promoted = promote.on_story_done(db, story)
    has_target = bool(story_target_branch(db, story))
    db.commit()
    promote.delete_branch(db, promoted)
    if not has_target:
        review_trigger.mark_dirty(story.project_id)
    payload = story_payload(story)
    bus.publish("story", {"story": payload})
    unblock.publish(resumed)
    log.info(
        "reconcile: story %s self-healed to done (merge commit %s)",
        story.id,
        merge_sha or "unknown",
    )


# slot_state per story id, in memory only (no DB column): what the story is
# doing in the slot pools right now. Read by story_payload, so the API and
# every SSE story event carry it; a restart starts with empty pools.
SLOT_WORKING = "working"
SLOT_WAITING_TESTS = "waiting_tests"
SLOT_WAITING_SLOT = "waiting_slot"
_SLOT_STATE: dict[str, str] = {}


def slot_state(story_id: str) -> str | None:
    return _SLOT_STATE.get(story_id)


@dataclass
class _SlotWaiter:
    story_id: str
    project_id: str | None
    weight: int
    max_slots: int | None
    urgent: bool
    seq: int
    future: asyncio.Future[None]
    enqueued_at: float
    aged_from: float  # enqueued_at minus the start wait brought along
    landing: bool = False  # its story is in `landing`; only the test pool
    reported: bool = False  # its long wait was handed out for a note
    short: bool = False  # runs named test files only; only the test pool
    overtaken: int = 0  # grants lost to short waiters
    turn: float | None = None  # Story.resumed_turn: in flight at a restart
    parked: bool = False  # gave its slot up until its pod can be made


class SlotPool:
    """A counted pool of concurrency slots with project-aware grants.

    Waiters sit in an explicit list of records (not an asyncio.Semaphore).
    Every grant (acquire, release, resize, cancel) runs the same rule:
    1. candidates are live waiters whose project holds fewer than its
       `max_slots` slots in THIS pool (capped waiters are skipped, urgent or
       not, and the scan continues past them);
    2. if any candidate is landing (its story is in status `landing`), the one
       of those that has waited longest wins (`waited_s` counts; tie: lowest
       sequence number), ahead of aged ones too; rules 3-8 are skipped;
    3. if any candidate was in flight at a restart (`turn` set), urgent ones of
       those go first, then the earliest turn wins; rules 4-8 are skipped;
    4. test pool only (`aged_normal_every` set): if the candidates include
       both an urgent one and a normal one that has waited SLOT_WAIT_LIMIT_S
       or longer, the aged normal one that has waited longest wins when at
       least `aged_normal_every` - 1 urgent grants were made since the last
       normal grant, else the urgent one that has waited longest, aged or not
       (tie: lowest sequence number); rules 5-8 are skipped. Every grant to a
       waiter counts, except to a landing or `turn` one; grants without
       waiting (the `acquire` fast path, `try_acquire`) do not;
    5. if any candidate has waited SLOT_WAIT_LIMIT_S or longer (the start wait
       it brought along, `waited_s`, counts), urgent ones of those go first,
       then the one that has waited longest wins (tie: lowest sequence
       number); rules 6-8 are skipped;
    6. if any candidate is urgent, only urgent candidates compete;
    7. the lowest held/weight ratio wins (cross-multiplied, no floats);
    8. a tie goes to the lowest sequence number, i.e. the longest wait;
    9. if the winner is neither landing nor short and was overtaken fewer
       than SHORT_OVERTAKES_MAX times, the short candidate (urgent only, if
       the winner is urgent) that has waited longest takes the slot instead,
       and the winner counts one more overtake. This holds for a restart or
       aged winner too.
    Within one project that is plain FIFO, landing stories and short runs
    aside.
    Only the test pool receives landing waiters; the model pool never does.
    Landing first cannot starve the others for ever: each story has at most
    MAX_CONFLICT_ROUNDS counted conflict rounds, each with a finite number of
    slot uses; a round repeated after a restart, provider hold or landing
    pause is not counted, but each repeat needs a new such event; and new
    landing stories only come from code approvals, so their supply is finite.
    The pool records which story (and project) holds each slot. `resize()`
    (called every tick) never interrupts a holder; a smaller size only blocks
    new grants.
    A holder whose worker pod cannot be made yet may `park()`: it gives the
    slot up but keeps its record (place, age, overtakes), is skipped by grants
    and still counts as waiting, until it `resume()`s or `leave()`s. Parked
    stories and a holder that wants a new pod share one line for pod room,
    ranked by rules 1-8 (`room_leader`); only its first may try."""

    def __init__(
        self,
        name: str,
        size: int,
        on_change: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        aged_normal_every: int | None = None,
    ) -> None:
        self.clock = clock
        self.name = name
        self.aged_normal_every = aged_normal_every
        # urgent grants since the last normal one (rule 4)
        self._urgent_run = 0
        self.size = max(1, int(size))
        self.on_change = on_change
        self._holders: list[tuple[str, str | None]] = []
        self._waiters: list[_SlotWaiter] = []
        self._records: dict[str, _SlotWaiter] = {}  # one per holder
        self._seq = 0
        # drain: holders keep their slots, nobody new is granted one
        self.paused = False

    def holders(self) -> list[str]:
        return [sid for sid, _ in self._holders]

    def waiting(self) -> list[str]:
        return [w.story_id for w in self._waiters if not w.future.done()]

    def resize(self, size: int) -> None:
        size = max(1, int(size))
        if size != self.size:
            self.size = size
            self._grant()

    def _held(self, project_id: str | None, excluding: tuple[str, ...] = ()) -> int:
        return sum(
            1 for sid, pid in self._holders if pid == project_id and sid not in excluding
        )

    async def acquire(
        self,
        story_id: str,
        *,
        project_id: str | None = None,
        weight: int = 1,
        max_slots: int | None = None,
        urgent: bool = False,
        waited_s: float = 0.0,
        landing: bool = False,
        short: bool = False,
        turn: float | None = None,
    ) -> None:
        free = (
            not self.paused
            and not any(not w.future.done() for w in self._waiters)
            and len(self._holders) < self.size
            and (max_slots is None or self._held(project_id) < max_slots)
        )
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._seq += 1
        now = self.clock()
        record = _SlotWaiter(
            story_id,
            project_id,
            weight,
            max_slots,
            urgent,
            self._seq,
            fut,
            enqueued_at=now,
            aged_from=now - waited_s,
            landing=landing,
            short=short,
            turn=turn,
        )
        if free:
            fut.set_result(None)
            self._records[story_id] = record
            self._holders.append((story_id, project_id))
            self._changed()
            return
        self._waiters.append(record)
        # a new waiter can be eligible even when every earlier one is capped
        self._grant()
        await self._await_grant(story_id, fut)

    async def _await_grant(self, story_id: str, fut: asyncio.Future[None]) -> None:
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                # granted in the same step as the cancel: hand it back
                self.release(story_id)
            else:
                fut.cancel()
                self._waiters = [w for w in self._waiters if w.future is not fut]
                self._grant()
            raise

    def park(self, story_id: str) -> None:
        """Give the holder's slot up and put its record back in its place."""
        record = self._records.pop(story_id)
        self._drop_holder(story_id)
        record.parked = True
        record.future = asyncio.get_running_loop().create_future()
        at = next(
            (i for i, w in enumerate(self._waiters) if w.seq > record.seq),
            len(self._waiters),
        )
        self._waiters.insert(at, record)
        self._grant()

    async def resume(self, story_id: str) -> None:
        """A parked story wants a slot again, by the usual grant rules."""
        record = next(w for w in self._waiters if w.story_id == story_id and w.parked)
        record.parked = False
        self._grant()
        await self._await_grant(story_id, record.future)

    def leave(self, story_id: str) -> None:
        """Remove the story's parked record, when it has one."""
        for w in self._waiters:
            if w.story_id == story_id and w.parked:
                self._waiters.remove(w)
                w.future.cancel()
                self._grant()
                return

    def room_leader(self, story_id: str) -> str | None:
        """Who is first in the line for pod room when `story_id` asks: the
        parked stories and the asker. A slot the asker holds is not counted."""
        line = [w for w in self._waiters if w.parked and not w.future.done()]
        own = self._records.get(story_id)
        if own is not None:
            line.append(own)
        held: dict[str | None, int] = {}
        for sid, pid in self._holders:
            if sid != story_id:
                held[pid] = held.get(pid, 0) + 1
        picked = self._pick(line, held)
        return picked[0].story_id if picked else None

    def _pick(
        self, waiters: list[_SlotWaiter], held: dict[str | None, int]
    ) -> tuple[_SlotWaiter, list[_SlotWaiter]] | None:
        """(best candidate by rules 1-8, all candidates of rule 1); None when
        every waiter's project is at its cap. Changes nothing."""
        cands = [
            w
            for w in waiters
            if w.max_slots is None or held.get(w.project_id, 0) < w.max_slots
        ]
        if not cands:
            return None
        eligible = cands
        now = self.clock()
        landing = [w for w in cands if w.landing]
        marked = [w for w in cands if w.turn is not None]
        aged = [w for w in cands if now - w.aged_from >= SLOT_WAIT_LIMIT_S]
        urgent = [w for w in cands if w.urgent]
        aged_normal = [w for w in aged if not w.urgent]
        if landing:
            cands = [min(landing, key=lambda w: (w.aged_from, w.seq))]
        elif marked:
            cands = [min(marked, key=lambda w: (not w.urgent, w.turn, w.seq))]
        elif self.aged_normal_every is not None and urgent and aged_normal:
            due = self._urgent_run >= self.aged_normal_every - 1
            group = aged_normal if due else urgent
            cands = [min(group, key=lambda w: (w.aged_from, w.seq))]
        elif aged:
            cands = [min(aged, key=lambda w: (not w.urgent, w.aged_from, w.seq))]
        elif urgent:
            cands = urgent
        best = cands[0]
        for w in cands[1:]:
            # held_w/weight_w < held_best/weight_best, cross-multiplied
            lhs = held.get(w.project_id, 0) * best.weight
            rhs = held.get(best.project_id, 0) * w.weight
            if lhs < rhs or (lhs == rhs and w.seq < best.seq):
                best = w
        return best, eligible

    def try_acquire(self, story_id: str) -> bool:
        """A slot only when one is free and nobody waits; never queues."""
        if self.paused or self.waiting() or len(self._holders) >= self.size:
            return False
        self._holders.append((story_id, None))
        self._changed()
        return True

    def release(self, story_id: str) -> None:
        self._records.pop(story_id, None)
        self._drop_holder(story_id)
        self._grant()

    def _drop_holder(self, story_id: str) -> None:
        for i, (sid, _) in enumerate(self._holders):
            if sid == story_id:
                del self._holders[i]
                break

    def _grant(self) -> None:
        self._waiters = [w for w in self._waiters if not w.future.done()]
        while not self.paused and len(self._holders) < self.size:
            held: dict[str | None, int] = {}
            for _, pid in self._holders:
                held[pid] = held.get(pid, 0) + 1
            picked = self._pick([w for w in self._waiters if not w.parked], held)
            if picked is None:
                break
            best, eligible = picked
            if not (best.landing or best.short) and best.overtaken < SHORT_OVERTAKES_MAX:
                shorts = [w for w in eligible if w.short and (w.urgent or not best.urgent)]
                if shorts:
                    best.overtaken += 1
                    best = min(shorts, key=lambda w: (w.aged_from, w.seq))
            if not (best.landing or best.turn is not None):
                self._urgent_run = self._urgent_run + 1 if best.urgent else 0
            self._waiters.remove(best)
            self._records[best.story_id] = best
            self._holders.append((best.story_id, best.project_id))
            best.future.set_result(None)
        self._changed()

    def take_long_waits(self) -> list[tuple[str, float]]:
        """(story_id, waited_s) of the live waiters at or past the limit that
        were not returned before."""
        now = self.clock()
        out: list[tuple[str, float]] = []
        for w in self._waiters:
            waited = now - w.enqueued_at
            if not w.future.done() and not w.reported and waited >= SLOT_WAIT_LIMIT_S:
                w.reported = True
                out.append((w.story_id, waited))
        return out

    def _changed(self) -> None:
        if self.on_change is not None:
            try:
                self.on_change()
            except Exception:  # noqa: BLE001 - a listener never breaks a grant
                log.exception("slot pool %s change listener failed", self.name)


class StoryRunner:
    def __init__(
        self,
        engine: Engine,
        gateway: ProviderGateway,
        *,
        registry: ProviderRegistry,
    ) -> None:
        self.engine = engine
        self.gateway = gateway
        self.registry = registry
        self._running: set[str] = set()
        self._draining = False
        self._boot_id = uuid.uuid4().hex
        self._resumed: set[str] = set()
        # set on pool release and sweep completion; drain() waits on it
        self._drain_wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        # in-flight pipeline task per story id — the handles the scheduler
        # drops on the floor today; cancellation (and clean shutdowns) need
        # them, _running alone only knows the id
        self._tasks: dict[str, asyncio.Task] = {}
        # live conflict-round task per landing story (see _run_conflict_round)
        self._conflict_tasks: dict[str, asyncio.Task] = {}
        # patient rate-limit retries: story id -> (not_before, attempt)
        self._backoff: dict[str, tuple[float, int]] = {}
        self._devnode_wait_since: dict[str, datetime] = {}
        # why each waiting story was last put back: cap, quota or urgent:<id>
        self._devnode_wait_reason: dict[str, str] = {}
        # phase notes held back until the phase really starts (gate or slot passed)
        self._pending_phase: dict[str, list[tuple]] = {}
        # runs picked up while the story was already waiting for a dev-node
        # slot: saved status stays queued, no status events, until the gate
        # passes (_commit_pickup). Memory only.
        self._silent_pickup: set[str] = set()
        # silent runs that ended without reaching the gate: the next pickup is
        # recorded, so that its failure can land
        self._silent_ungated: set[str] = set()
        # story id -> the startable_since its start_wait_long note was for
        self._start_wait_noted: dict[str, str] = {}
        # why the last _execute_story call returned without running, per
        # story id: _run_coder reads it when the story is left stuck
        self._exec_return_reason: dict[str, str] = {}
        # consecutive provider-error attempts per story id — kept apart from
        # `_backoff` because _tick pops the backoff slot at pickup, and the
        # attempt count must survive that to make max_provider_retries bind
        self._attempts: dict[str, int] = {}
        # last cumulative prompt_tokens per running story (provider-error facts)
        self._prompt_tokens: dict[str, int] = {}
        # watchdog: story id -> time.monotonic() of the last sign of life on
        # the run's event stream (or of its launch, so a story that hasn't
        # produced its first event yet is never falsely stale)
        self._last_event: dict[str, float] = {}
        # watchdog phase floors: story id -> time.monotonic() until which the
        # sweep must spare the run, because it is inside a phase with its own
        # wall-clock bound (verify subprocess, guarded tool call, headless
        # CODE run). Every stamp site clears in finally, and _discard_run /
        # cancel pop the entry — a leaked floor would immunize a hung run
        # forever, the one failure mode this mechanism must not have.
        self._watchdog_floor: dict[str, float] = {}
        # provider usage-limit holds: provider id -> (until_utc, reason).
        # Stored in their own AppSetting row, so a restart keeps them.
        self._provider_holds: dict[str, tuple[datetime, str]] = {}
        self._load_provider_holds()
        # "stays queued" log dedupe: story id -> (hold key, until) last logged
        self._hold_logged: dict[str, tuple[str, datetime]] = {}
        self._watchdog_q: asyncio.Queue[str] | None = None
        # next time.monotonic() the land poller may hit Gitea (0 = now);
        # spacing only — all land state lives on the Story row, so a
        # restart resumes from the DB, never from this attribute
        self._next_land_poll: float = 0.0
        # separate throttle for the failed-reconcile sweep: sharing
        # _next_land_poll would let whichever sweep runs first starve the
        # other for the life of the process
        self._next_reconcile_sweep: float = 0.0
        self._next_live_check: float = 0.0
        self._next_push_sweep: float = 0.0
        # per story, the head of a merge a limit would still take back: not
        # pushed while it is the branch head
        self._undoable: dict[str, str] = {}
        # next time.monotonic() the review trigger runs without a dirty project
        self._next_review_check: float = 0.0
        # next time.monotonic() the schedules are checked for a due firing
        self._next_schedule_check: float = 0.0
        # next time.monotonic() the memory search index is brought up to date
        self._next_memory_index: float = 0.0
        # next time.monotonic() the full memory source sweep is due (0 = at boot)
        self._next_memory_sources: float = 0.0
        # next time.monotonic() events are read for memory candidates
        self._next_memory_capture: float = 0.0
        self._memory_landings_done = False  # the one-off step of memory_capture
        # next time.monotonic() rejections are compared for repeats
        self._next_memory_repeats: float = 0.0
        # the daily memory batch: its task, the next due check, and the week
        # whose cap was logged
        self._memory_batch_task: asyncio.Task | None = None
        self._next_memory_batch: float = 0.0
        self._memory_cap_logged: datetime | None = None
        # dedicated threads for the blocking Gitea/git sweeps: a stuck call
        # must never starve the default executor that verify and git use
        self._gitea_pool = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="fubala-gitea"
        )
        # sweep name -> (future, monotonic start) of its in-flight run
        self._sweeps_inflight: dict[str, tuple[asyncio.Future[Any], float]] = {}
        # next monotonic time the orphaned-process-group sweep may run
        # (FUBALA_PROC_SWEEP_INTERVAL, default 600s); `start()` primes it to 0
        # so the first tick after a restart sweeps immediately
        self._next_proc_sweep: float = 0.0
        # retention sweep (app/retention.py): next monotonic time it may run,
        # and the thread running it (None = idle); `start()` sets the first
        # run FUBALA_RETENTION_FIRST_DELAY (default 600s) out
        self._next_retention: float = 0.0
        self._retention_fut: asyncio.Future[Any] | None = None
        # heartbeat for /health: when the last tick COMPLETED and the poll
        # interval the loop last observed. `start()` stamps immediately (a
        # fresh process is alive by definition, so post-restart probes answer
        # 200); the loop re-stamps only after a completed tick — a loop alive
        # but stuck retrying a locked database must read as stalled, not
        # healthy. In-memory on purpose: health must answer while the DB is
        # locked, and a restart (which resets it) is exactly what the probe
        # exists to trigger.
        self._last_tick_at: datetime | None = None
        self._tick_interval: float = float(DEFAULTS["story_poll_interval"])
        # train CI hold log de-dup (in memory: one line per batch per process)
        self._train_ci_hold_logged: set[str] = set()
        self._train_ci_expired_logged: set[str] = set()
        # worker pods: one verify-only executor per coder run (run_executor
        # verify|pod); absent = the run verifies in-process
        self._executors: dict[str, pods.PodExecutor] = {}
        # why the last executor build of a story failed (pod mode waits on it)
        self._executor_errors: dict[str, str] = {}
        # conflict rounds keep their pod apart: the slot code would send a
        # landing story in _executors through the run gate
        self._conflict_executors: dict[str, pods.PodExecutor] = {}
        self._conflict_retry_at: dict[str, float] = {}
        # the last wait reason noted per story waiting in ai_review: a retry
        # that passes the gate and fails again writes no second note
        self._review_wait_noted: dict[str, str] = {}
        # staged story refs per run: (dir outside every git tree, manifest)
        self._refs: dict[str, tuple[Path, list[dict]]] = {}
        # side-work report bodies of the story's current execution, for review
        self._side_work_reports: dict[str, dict[str, None]] = {}
        # next monotonic time the live worker pods get their heartbeat touch
        self._next_pod_beat: float = 0.0
        # concurrency is slots, not stories: any number of stories is in
        # flight, a story holds a model slot only while a model call runs and
        # a test slot only while its verify runs. Sizes are re-read every
        # tick (model_slots, test_slots).
        self._model_pool = SlotPool(
            "model", int(DEFAULTS["model_slots"]), self._on_pool_change
        )
        self._test_pool = SlotPool(
            "test",
            int(DEFAULTS["test_slots"]),
            self._on_pool_change,
            aged_normal_every=AGED_NORMAL_EVERY,
        )
        self._slot_states: dict[str, str] = {}
        # post-merge check: the in-flight run task per project, and the
        # monotonic time before which a failed start is not retried
        self._postmerge_tasks: dict[str, asyncio.Task] = {}
        self._postmerge_retry_at: dict[str, float] = {}
        self._postmerge_head_poll_at: dict[str, float] = {}
        # projects whose in-flight run was killed by a drain: the killed
        # command's non-zero rc must not be recorded as a red result
        self._postmerge_interrupted: set[str] = set()
        # coder runs whose worker pod / backend-node claim was set up inside
        # their first granted model slot (never at pickup)
        self._gated: set[str] = set()

    def is_running(self, story_id: str) -> bool:
        return story_id in self._running

    # -- slots -----------------------------------------------------------

    def _test_queue_hold(self, story: Story, settings: dict[str, Any]) -> str | None:
        """Why a new coder run must not start now because of the test queue,
        None when it may."""
        limit = settings.get("max_waiting_for_tests")
        if limit is None:
            limit = 2 * int(settings["test_slots"])
        waiting = len(
            {s for s in self._test_pool.waiting() if not s.startswith("postmerge:")}
        )
        if (
            not limit
            or waiting < limit
            or story.kind not in (None, StoryKind.CODE)
            or story.priority == StoryPriority.URGENT
            or not _routes_to_coder(story, story.status)
        ):
            return None
        # a base_ref in `executing` is an interrupted run, which resumes
        if not (
            story.status == StoryStatus.QUEUED
            or (story.status == StoryStatus.EXECUTING and story.base_ref is None)
        ):
            return None
        return f"{_TEST_QUEUE_PREFIX}{waiting} stories queue for tests"

    def _publish_slot_states(self) -> None:
        """Recompute every story's slot_state from the two pools and publish
        the ones that changed (SSE `story_slot`)."""
        states: dict[str, str] = {}
        for sid in self._model_pool.waiting():
            states[sid] = SLOT_WAITING_SLOT
        for sid in self._test_pool.waiting() + self._test_pool.holders():
            if not sid.startswith("postmerge:"):  # not a story
                states[sid] = SLOT_WAITING_TESTS
        for sid in self._model_pool.holders():
            if sid != memory_batch.HOLDER:  # not a story
                states[sid] = SLOT_WORKING
        changed = [
            sid
            for sid in set(self._slot_states) | set(states)
            if self._slot_states.get(sid) != states.get(sid)
        ]
        for sid in changed:
            if sid in states:
                _SLOT_STATE[sid] = states[sid]
            else:
                _SLOT_STATE.pop(sid, None)
        self._slot_states = states
        for sid in changed:
            bus.publish("story_slot", {"story_id": sid, "slot_state": states.get(sid)})

    def _slot_inputs(
        self, story_id: str, *, with_landing: bool = False
    ) -> dict[str, Any]:
        """The grant inputs of one story, from one short DB read. `with_landing`
        adds the `landing` flag, which only the test pool takes."""
        with Session(self.engine) as db:
            story = db.get(Story, story_id)
            extra = (
                {"landing": story is not None and story.status == StoryStatus.LANDING}
                if with_landing
                else {}
            )
            if story is None:
                return {
                    "project_id": None, "weight": 1, "max_slots": None, "urgent": False,
                    "waited_s": 0, **extra,
                }
            urgent = story.priority == StoryPriority.URGENT
            since = _as_utc(story.startable_since)
            waited_s = max((utcnow() - since).total_seconds(), 0.0) if since else 0
            if story.resumed_turn is not None:
                extra["turn"] = _as_utc(story.resumed_turn).timestamp()
            project = db.get(Project, story.project_id) if story.project_id else None
            if project is None:
                return {
                    "project_id": None, "weight": 1, "max_slots": None, "urgent": urgent,
                    "waited_s": waited_s, **extra,
                }
            return {
                "project_id": project.id,
                "weight": project.weight or 1,
                "max_slots": project.max_slots,
                "urgent": urgent,
                "waited_s": waited_s,
                **extra,
            }

    def _start_post_merge_runs(self) -> None:
        """Start at most one in-process post-merge run per active project with
        'pending' stories. The run is its own task: the tick never awaits it."""
        if self._draining:
            return
        now = time.monotonic()
        with Session(self.engine) as db:
            pids = db.exec(
                select(Story.project_id)
                .where(Story.post_merge_state == "pending", Story.project_id.is_not(None))
                .distinct()
            ).all()
            for pid in pids:
                task = self._postmerge_tasks.get(pid)
                if task is not None and not task.done():
                    continue
                if self._postmerge_retry_at.get(pid, 0.0) > now:
                    continue
                project = db.get(Project, pid)
                if project is None or not post_merge.is_active(project):
                    continue
                self._postmerge_tasks[pid] = asyncio.create_task(self._post_merge_run(pid))
            # trigger (b): re-run after a red run once the default-branch head moves
            pending = set(pids)
            for project in db.exec(select(Project)).all():
                pid = project.id
                if pid in pending or not post_merge.is_active(project):
                    continue
                task = self._postmerge_tasks.get(pid)
                if task is not None and not task.done():
                    continue
                if self._postmerge_retry_at.get(pid, 0.0) > now:
                    continue
                if now < self._postmerge_head_poll_at.get(pid, 0.0):
                    continue
                last = db.exec(
                    select(PostMergeRun)
                    .where(
                        PostMergeRun.project_id == pid,
                        PostMergeRun.status.in_(["green", "red"]),
                    )
                    .order_by(PostMergeRun.started_at.desc())
                    .limit(1)
                ).first()
                if last is None or last.status != "red":
                    continue
                self._postmerge_head_poll_at[pid] = now + 60.0
                self._postmerge_tasks[pid] = asyncio.create_task(
                    self._post_merge_recheck(pid, last.head_sha)
                )

    def _default_head_kwargs(self, project: Project) -> dict[str, Any]:
        from .forge import forge_for

        kwargs: dict[str, Any] = {"delivery": project.delivery}
        if project.delivery == "push":
            kwargs.update(
                forge=forge_for(project),
                api_base=project.pr_api_base or "",
                pr_repo=project.pr_repo or "",
                token=forge_errors.read_token(project.pr_token_file or ""),
                base_branch=project.pr_base_branch,
            )
        return kwargs

    async def _post_merge_recheck(self, pid: str, red_head: str) -> None:
        try:
            with Session(self.engine) as db:
                project = db.get(Project, pid)
                if project is None or not post_merge.is_active(project):
                    return
                root = project.root
                kwargs = self._default_head_kwargs(project)
            head = await asyncio.to_thread(workspaces.default_branch_head, root, **kwargs)
            if not head or head == red_head:
                return
            await self._post_merge_run(pid, head=head, cover_stories=False)
        except Exception:  # noqa: BLE001 - a recheck must never leak out of its task
            log.exception("post-merge recheck for project %s failed", pid)
        finally:
            self._postmerge_tasks.pop(pid, None)

    async def _post_merge_run(
        self, pid: str, *, head: str | None = None, cover_stories: bool = True
    ) -> None:
        if self._draining:
            return
        run_id: str | None = None
        root = ""
        wt_made = False
        slot_key = f"postmerge:{pid}"
        slot_held = False

        def _mark_interrupted(
            tail: str, rc: int | None, *, keep_exit_code: bool = False
        ) -> None:
            with session_scope(self.engine) as db:
                row = db.get(PostMergeRun, run_id)
                if row is not None:
                    row.status = "interrupted"
                    if not keep_exit_code:
                        row.exit_code = rc
                    row.finished_at = utcnow()
                    row.output_tail = tail
                    db.add(row)

        try:
            with Session(self.engine) as db:
                project = db.get(Project, pid)
                if project is None or not post_merge.is_active(project):
                    return
                root = project.root
                command = project.post_merge_command or ""
                weight = project.weight or 1
                max_slots = project.max_slots
                kwargs = self._default_head_kwargs(project) if head is None else {}
            covered: list[str] = []
            if cover_stories:
                with Session(self.engine) as db:
                    covered = list(
                        db.exec(
                            select(Story.id).where(
                                Story.project_id == pid,
                                Story.post_merge_state.in_(["pending", "red"]),
                            )
                        ).all()
                    )
            if head is None:
                head = await asyncio.to_thread(workspaces.default_branch_head, root, **kwargs)
            if not head:
                log.info("post-merge run for project %s: default branch head unresolved", pid)
                self._postmerge_retry_at[pid] = time.monotonic() + 60.0
                return
            try:
                wt = await asyncio.to_thread(
                    workspaces.create_postmerge_worktree, root, pid, head
                )
            except Exception as e:  # noqa: BLE001
                wt_made = True  # a half-made checkout is cleared below
                log.warning(
                    "post-merge checkout for project %s failed: %s", pid, redact_secrets(str(e))
                )
                self._postmerge_retry_at[pid] = time.monotonic() + 60.0
                return
            wt_made = True
            with session_scope(self.engine) as db:
                row = PostMergeRun(project_id=pid, head_sha=head, status="running")
                db.add(row)
                run_id = row.id
            timeout = float(load_settings(self.engine).get("verify_timeout", 600))
            await self._test_pool.acquire(
                slot_key, project_id=pid, weight=weight, max_slots=max_slots
            )
            slot_held = True
            executor: pods.PodExecutor | None = None
            try:
                settings = load_settings(self.engine)
                mode = str(settings.get("run_executor") or "in_process")
                try:
                    if mode in ("verify", "pod"):
                        executor = await asyncio.to_thread(
                            pods.build_executor,
                            mode,
                            f"postmerge-{pid}",
                            settings,
                            story_log=lambda text: log.info(
                                "post-merge %s: %s", pid, text.strip()
                            ),
                        )
                except pods.PodUnavailable as e:
                    log.info("post-merge run for project %s waits for a pod: %s", pid, e)
                except Exception:  # noqa: BLE001 - a pod problem must not stop the run
                    log.exception("post-merge executor for project %s not built", pid)
                    executor = None
                try:
                    rc, output = await asyncio.to_thread(
                        _run_verify_command,
                        wt,
                        command,
                        timeout,
                        root,
                        slot_key,
                        executor,
                        allow_local=mode != "pod",
                    )
                finally:
                    if executor is not None:
                        try:
                            await asyncio.to_thread(executor.close)
                        except Exception:  # noqa: BLE001
                            log.exception("post-merge pod of project %s not closed", pid)
            finally:
                self._test_pool.release(slot_key)
                slot_held = False
            safe_output = redact_secrets(output or "")
            if pid in self._postmerge_interrupted or self._draining:
                tail = (
                    trim_output(safe_output) + "\n" if safe_output else ""
                ) + "interrupted by drain"
                _mark_interrupted(tail, rc)
                return
            green = rc == 0
            with session_scope(self.engine) as db:
                row = db.get(PostMergeRun, run_id)
                row.status = "green" if green else "red"
                row.exit_code = rc
                row.finished_at = utcnow()
                row.output_tail = trim_output(safe_output)
                db.add(row)
                reason = next(
                    (ln.strip() for ln in reversed(safe_output.splitlines()) if ln.strip()),
                    f"exit {rc}",
                )[:200]
                for sid in covered:
                    story = db.get(Story, sid)
                    if story is not None:
                        story.post_merge_state = None if green else "red"
                        db.add(story)
                        note = {
                            "post_merge": True,
                            "result": "green" if green else "red",
                            "head_sha": head,
                            "run_id": run_id,
                            "exit_code": rc,
                        }
                        if not green:
                            note["output_tail"] = safe_output[-200:]
                        record_event(db, sid, "note", note)
                        if not green:
                            record_event(
                                db,
                                sid,
                                "post_merge_red",
                                {"run_id": run_id, "head_sha": head, "reason": reason},
                            )
                proj = db.get(Project, pid)
                if proj is not None:
                    post_merge.update_landing_pause(proj, green=green, head=head)
                    db.add(proj)
            if not green and covered:
                bus.publish("post_merge_red", {"project_id": pid, "run_id": run_id})
        except pods.FallbackCapFull:
            log.info("post-merge run for project %s skipped: no pod or fallback cap full", pid)
            self._postmerge_retry_at[pid] = time.monotonic() + 60.0
            if run_id is not None:
                try:
                    with session_scope(self.engine) as db:
                        row = db.get(PostMergeRun, run_id)
                        if row is not None:
                            db.delete(row)
                except Exception:  # noqa: BLE001
                    log.exception("post-merge run %s could not be removed", run_id)
        except asyncio.CancelledError:
            if run_id is not None:
                try:
                    _mark_interrupted("interrupted by drain", None)
                except Exception:  # noqa: BLE001
                    log.exception("post-merge run %s could not be marked interrupted", run_id)
            raise
        except Exception as e:  # noqa: BLE001 - a run must never leak out of its task
            msg = redact_secrets(str(e))
            log.exception("post-merge run for project %s failed", pid)
            self._postmerge_retry_at[pid] = time.monotonic() + 60.0
            if run_id is not None:
                try:
                    _mark_interrupted(msg, None, keep_exit_code=True)
                except Exception:  # noqa: BLE001
                    log.exception("post-merge run %s could not be marked interrupted", run_id)
        finally:
            self._postmerge_interrupted.discard(pid)
            if slot_held:
                self._test_pool.release(slot_key)
            if wt_made:
                try:
                    await asyncio.to_thread(workspaces.remove_postmerge_worktree, root, pid)
                except Exception:  # noqa: BLE001
                    log.exception("post-merge checkout of project %s not removed", pid)
            self._postmerge_tasks.pop(pid, None)

    def _live_pod(self, story_id: str) -> str | None:
        """The name of the run's live worker pod, None when it has none."""
        executor = self._executors.get(story_id)
        return getattr(executor, "pod_name", None)

    def _pod_note(self, story_id: str, kind: str, data: dict[str, Any]) -> None:
        """One pod-measurement note (own session). Never fails a run."""
        if story_id.startswith(("postmerge:", "postmerge-")):  # not a story
            return
        try:
            with Session(self.engine) as db:
                record_event(db, story_id, "note", {"kind": kind, **data})
                db.commit()
        except Exception:  # noqa: BLE001 - a measurement never fails a run
            log.debug("pod note %s for %s failed", kind, story_id, exc_info=True)

    @contextlib.contextmanager
    def _pod_wait(self, story_id: str, wait_kind: str) -> Iterator[None]:
        """Measure one wait that holds a live worker pod; no pod at the
        moment the wait starts = no events. The end event is written on every
        exit, a cancel included."""
        pod = self._live_pod(story_id)
        if pod is None:
            yield
            return
        started = time.monotonic()
        self._pod_note(story_id, "pod_wait_start", {"pod": pod, "wait_kind": wait_kind})
        try:
            yield
        finally:
            self._pod_note(
                story_id,
                "pod_wait_end",
                {
                    "pod": pod,
                    "wait_kind": wait_kind,
                    "wait_s": round(time.monotonic() - started, 3),
                },
            )

    @contextlib.asynccontextmanager
    async def _model_slot(self, story_id: str) -> AsyncIterator[None]:
        """Held around one LLM call (spec writer, AI reviewer, coder round,
        code reviewer) and nothing else. Released on normal exit and on any
        exception, a 429 included: provider holds, verify, review queues and
        human gates all wait outside it."""
        queued_at = self._model_pool.clock()
        with self._pod_wait(story_id, "model_slot"):
            await self._model_pool.acquire(story_id, **self._slot_inputs(story_id))
        try:
            waited = self._model_pool.clock() - queued_at
            if story_id in self._running:
                # the watchdog measures silence from the grant, not the queue
                self._last_event[story_id] = time.monotonic()
            needed_s = None
            executor = self._executors.get(story_id)
            if waited >= SLOT_WAIT_LIMIT_S and getattr(executor, "mode", None) == "pod":
                settings = load_settings(self.engine)
                needed_s = pods.EXEC_MARGIN + float(
                    settings.get("headless_timeout_seconds")
                    or headless_exec.HEADLESS_TIMEOUT_DEFAULT
                )
            if await self._drop_ended_pod(story_id, needed_s):
                if not await self._fallback_gate(story_id):
                    raise _HeadlessRequeued()
            yield
        finally:
            self._model_pool.release(story_id)

    @contextlib.asynccontextmanager
    async def _test_slot(
        self, story_id: str, *, short: bool = False, executor: Any = None
    ) -> AsyncIterator[None]:
        """Held for one whole verify run (in-process or in the worker pod).
        Never taken while the story holds a model slot. With the `executor`
        the run will use, its pod is made inside the slot; while there is no
        room for it the story waits parked, without the slot and without
        losing its place."""
        queued_at = self._test_pool.clock()
        wait_over = asyncio.Event()
        give_back: asyncio.Task | None = None
        with self._pod_wait(story_id, "test_slot"):
            if self._live_pod(story_id) is not None:
                give_back = asyncio.create_task(self._return_pod_in_wait(story_id, wait_over))
            try:
                await self._test_pool.acquire(
                    story_id, short=short, **self._slot_inputs(story_id, with_landing=True)
                )
            except BaseException:
                if give_back is not None:
                    give_back.cancel()
                raise
        try:
            # a running check ends before the pod is used again
            wait_over.set()
            if give_back is not None:
                await give_back
            await self._after_test_grant(story_id, queued_at)
            await self._wait_for_pod_room(story_id, executor, queued_at)
            yield
        finally:
            self._test_pool.leave(story_id)
            self._test_pool.release(story_id)

    async def _after_test_grant(self, story_id: str, queued_at: float) -> None:
        waited = self._test_pool.clock() - queued_at
        if story_id in self._running:
            self._last_event[story_id] = time.monotonic()
        needed_s = None
        if waited >= SLOT_WAIT_LIMIT_S:
            settings = load_settings(self.engine)
            needed_s = pods.EXEC_MARGIN + float(settings.get("verify_timeout", 600))
        # the verify itself creates the replacement pod
        await self._drop_ended_pod(story_id, needed_s)

    async def _wait_for_pod_room(
        self, story_id: str, executor: Any, queued_at: float
    ) -> None:
        """Make the executor's pod for a granted test slot. Returns holding a
        slot: with the pod up, or for the call site's own `prepare()` to deal
        with whatever else went wrong."""
        prepare = getattr(executor, "prepare_in_wait", None)
        if prepare is None:
            return
        pool = self._test_pool
        parked = noted = False
        while not executor.disabled:
            pause: float = POD_ROOM_POLL_S
            reason = None
            if parked and (self._draining or pool.room_leader(story_id) != story_id):
                pass
            elif (
                not parked
                and executor.pod_name is None
                and (leader := pool.room_leader(story_id)) != story_id
            ):
                reason = f"waiting for pod room: behind parked story {leader}"
            else:
                limit = pods.pending_limit(load_settings(self.engine))
                self._set_watchdog_floor(story_id, max(limit, pods.PENDING_LIMIT))
                try:
                    await asyncio.to_thread(prepare)
                except pods.FallbackCapFull as e:
                    reason = getattr(e, "note", None) or f"waiting for pod room: {e}"
                    if not isinstance(e, pods.QuotaFull):
                        pause = FALLBACK_WAIT_SECONDS  # that attempt made a pod
                except Exception as e:  # noqa: BLE001 - the call site's prepare() decides
                    log.debug("pod for story %s not made in the test slot: %s", story_id, e)
                    break
                else:
                    if not parked:
                        return
                    await pool.resume(story_id)
                    parked = False
                    await self._after_test_grant(story_id, queued_at)
                    continue
                finally:
                    self._clear_watchdog_floor(story_id)
            if not parked:
                pool.park(story_id)
                parked = True
                if not noted:
                    noted = True
                    self._pod_note(story_id, "pod_note", {"message": redact_secrets(reason)})
            await asyncio.sleep(pause)
        if parked:
            await pool.resume(story_id)
            await self._after_test_grant(story_id, queued_at)

    async def _return_pod_in_wait(self, story_id: str, wait_over: asyncio.Event) -> None:
        """One attempt per test-slot wait: after POD_RETURN_WAIT_S give the
        run's pod back when all its work is on the story branch."""
        try:
            await asyncio.wait_for(wait_over.wait(), POD_RETURN_WAIT_S)
            return
        except TimeoutError:
            pass
        give_back = getattr(self._executors.get(story_id), "return_in_wait", None)
        if give_back is None:
            return

        def still_waiting() -> bool:
            return story_id in self._test_pool.waiting()

        try:
            tree, reason = await asyncio.to_thread(self._committed_tree, story_id)
            if tree is not None:
                returned, reason = await asyncio.to_thread(give_back, tree, still_waiting)
                if returned:
                    return
        except Exception as e:  # noqa: BLE001 - when in doubt the pod stays
            reason = f"check failed: {e}"
        if still_waiting():
            self._pod_note(
                story_id, "pod_note", {"message": f"pod kept: {redact_secrets(reason)}"}
            )

    def _committed_tree(self, story_id: str) -> tuple[str | None, str]:
        """(HEAD tree, "") of the story's worktree when all its work is
        committed on the story branch, else (None, why)."""
        with Session(self.engine) as db:
            story = db.get(Story, story_id)
            root = _story_project_root_for_diff(db, story) if story is not None else None
        if not root:
            return None, "no project root"
        wt = workspaces.worktree_path(root, story_id)
        if workspaces.merge_in_progress(wt):
            return None, "a merge is in progress"
        tree = workspaces.worktree_tree(wt)
        if workspaces.working_tree_hash(wt) != tree:
            return None, "the worktree has uncommitted work"
        if workspaces.branch_head(root, story_id) != workspaces.worktree_head(wt):
            return None, "the worktree is not at the story branch head"
        return tree, ""

    @contextlib.asynccontextmanager
    async def _coder_slot(self, story_id: str) -> AsyncIterator[None]:
        """The model slot of one coder round. The run's worker pod (or its
        backend-node fallback claim) is set up inside the run's FIRST granted
        slot, never at pickup: a story queued for a slot holds no pod, and
        queue time never counts against the pod's deadline. That first slot
        may precede a merge with main (_gate_before_merge). A full fallback
        cap requeues the story (the slot is released on the way out)."""
        async with self._model_slot(story_id):
            if story_id not in self._gated:
                self._stop_if_held(story_id)
            await self._gate_run(story_id)
            with self._pod_wait(story_id, "coder_round"):
                yield

    async def _gate_run(self, story_id: str) -> None:
        """Pass the run's fallback gate once; the caller holds a model slot."""
        if story_id not in self._gated:
            if not await self._fallback_gate(story_id):
                raise _HeadlessRequeued()
            self._gated.add(story_id)

    async def _gate_before_merge(self, story_id: str) -> None:
        """Make the run's pod before anything touches its branch. The slot is
        left again at once: the merge's conflict round takes its own."""
        async with self._model_slot(story_id):
            await self._gate_run(story_id)

    async def _drop_ended_pod(self, story_id: str, needed_s: float | None) -> bool:
        """After a slot grant: delete the run's worker pod when it ended (or
        cannot last `needed_s`) during the wait. True = dropped."""
        drop = getattr(self._executors.get(story_id), "drop_if_ended", None)
        if drop is None:
            return False
        return await asyncio.to_thread(drop, needed_s)

    def _note_long_slot_waits(self) -> None:
        """One `slot_wait_long` note per wait past SLOT_WAIT_LIMIT_S."""
        for wait_kind, pool in (
            ("model_slot", self._model_pool),
            ("test_slot", self._test_pool),
        ):
            for sid, waited in pool.take_long_waits():
                self._pod_note(
                    sid,
                    "slot_wait_long",
                    {
                        "wait_kind": wait_kind,
                        "wait_s": round(waited, 3),
                        "limit_s": SLOT_WAIT_LIMIT_S,
                    },
                )

    def _stamp_slot_waiters(self) -> None:
        """A run queued for a slot is silent on the bus by design; keep it
        fresh for the watchdog while it waits."""
        now = time.monotonic()
        for sid in self._model_pool.waiting() + self._test_pool.waiting():
            if sid in self._running:
                self._last_event[sid] = now

    def _report_proc_cleanup(
        self, story_id: str, reason: str, entries: list[dict[str, Any]]
    ) -> None:
        """procs reporter: one `proc_cleanup` note per process killed when a
        run ended. Own session (called from worker threads); the caller
        (procs.report) swallows failures."""
        if story_id.startswith(("postmerge:", "postmerge-")):  # not a story
            return
        with Session(self.engine) as db:
            for entry in entries:
                record_event(
                    db,
                    story_id,
                    "note",
                    {
                        "kind": "proc_cleanup",
                        "reason": reason,
                        "command": entry.get("command"),
                        "pid": entry.get("pid"),
                        "age_s": entry.get("age_s"),
                    },
                )
            db.commit()

    async def start(self) -> None:
        mode = str(load_settings(self.engine).get("run_executor") or "in_process")
        if mode == "in_process":
            log.warning(
                "run_executor=in_process: AI-written code runs on this server with "
                "the server user's rights"
            )
        elif mode == "verify":
            log.warning(
                "run_executor=verify: the coder still runs AI-written code on this "
                "server with the server user's rights"
            )
        procs.set_reporter(self._report_proc_cleanup)
        # the watchdog taps the existing bus instead of every call site:
        # story_log / story_progress already carry story_id on every round,
        # tool call and delta
        self._watchdog_q = await bus.subscribe()
        # startup sweep: a server that died hard (SIGKILL, OOM) left its
        # subprocess trees marked in /proc but nobody waiting — kill them
        # before the first tick, so they cannot burn CPU alongside the new
        # run. Runs in a thread: /proc scanning is sync and non-trivial.
        self._next_proc_sweep = 0.0
        self._next_retention = time.monotonic() + float(
            os.environ.get("FUBALA_RETENTION_FIRST_DELAY") or RETENTION_FIRST_DELAY
        )
        try:
            await asyncio.to_thread(procs.sweep, set(self._running))
        except Exception:  # noqa: BLE001 - a sweep failure must not stop startup
            log.exception("startup proc sweep failed")
        # worker pods of a previous backend process are orphans too (retry is
        # the strategy): delete every managed pod before the first tick,
        # bounded so an unreachable API server cannot hold startup
        try:
            await asyncio.wait_for(asyncio.to_thread(pods.sweep_pods, set()), 30.0)
        except Exception:  # noqa: BLE001 - a pod sweep failure must not stop startup
            log.exception("startup worker pod sweep failed")
        try:
            await asyncio.to_thread(self._recover_post_merge_runs)
        except Exception:  # noqa: BLE001 - a failed pass must not stop startup
            log.exception("startup post-merge recovery failed")
        try:
            await asyncio.to_thread(self._mark_resumed_orphans)
        except Exception:  # noqa: BLE001 - a failed pass must not stop startup
            log.exception("startup orphan note pass failed")
        try:
            await asyncio.to_thread(unblock.sweep_resumable, self.engine)
        except Exception:  # noqa: BLE001 - a failed sweep must not stop startup
            log.exception("startup unblock sweep failed")
        try:
            await asyncio.to_thread(review_trigger.check_all, self.engine)
        except Exception:  # noqa: BLE001 - a failed check must not stop startup
            log.exception("startup review trigger check failed")
        self._next_review_check = time.monotonic() + review_trigger.REVIEW_CHECK_INTERVAL
        # heartbeat primed BEFORE the task exists: probes during the first
        # tick window answer 200, never "stalled"
        self._last_tick_at = utcnow()
        self._task = asyncio.create_task(self._loop())

    def _recover_post_merge_runs(self) -> None:
        """Boot: a run still 'running' died with the old process. Mark it
        'interrupted' (no story state changes: the next tick starts a fresh
        run) and remove any leftover checkout."""
        with session_scope(self.engine) as db:
            for row in db.exec(
                select(PostMergeRun).where(PostMergeRun.status == "running")
            ).all():
                row.status = "interrupted"
                row.finished_at = utcnow()
                row.output_tail = "interrupted: server restarted"
                db.add(row)
        with Session(self.engine) as db:
            projects = [(p.id, p.root) for p in db.exec(select(Project)).all()]
        for pid, root in projects:
            try:
                if workspaces.postmerge_worktree_path(root, pid).exists():
                    workspaces.remove_postmerge_worktree(root, pid)
                    log.info("removed leftover post-merge checkout of project %s", pid)
            except Exception:  # noqa: BLE001 - boot must never fail on one project
                log.exception("leftover post-merge checkout of project %s not removed", pid)

    def _mark_resumed_orphans(self) -> None:
        """Leave one `resumed_after_restart` note per server-run orphan per
        boot and set its `resumed_turn`, if empty. Status, worktree and
        base_ref stay as they are: `_tick` resumes."""
        with session_scope(self.engine) as db:
            stories = db.exec(
                select(Story).where(
                    Story.status.in_(
                        [
                            StoryStatus.IN_PROGRESS,
                            StoryStatus.EXECUTING,
                            StoryStatus.AI_REVIEW,
                        ]
                    ),
                    or_(Story.kind.is_(None), Story.kind != StoryKind.TASK),
                    or_(
                        Story.execution.is_(None),
                        Story.execution == StoryExecution.INTERNAL,
                        Story.execution == StoryExecution.HEADLESS,
                    ),
                )
            ).all()
            executors = {
                p.id: (p.executor or StoryExecution.INTERNAL)
                for p in db.exec(select(Project)).all()
            }
            noted: list[tuple[tuple, Story]] = []
            for story in stories:
                if effective_execution(story, executors.get(story.project_id)) not in (
                    StoryExecution.INTERNAL,
                    StoryExecution.HEADLESS,
                ):
                    continue
                events = db.exec(
                    select(StoryEvent)
                    .where(
                        StoryEvent.story_id == story.id,
                        StoryEvent.kind.in_(["note", "status"]),
                    )
                    .order_by(StoryEvent.id)
                ).all()
                last_status = 0
                last_interrupted = 0
                last_resumed = 0
                test_turn = None
                done = False
                for e in events:
                    if e.kind == "status":
                        last_status = e.id
                        continue
                    try:
                        data = json.loads(e.data or "{}")
                    except ValueError:
                        continue
                    if not isinstance(data, dict):
                        continue
                    if data.get("kind") == "resumed_after_restart":
                        last_resumed = e.id
                        done = done or data.get("boot_id") == self._boot_id
                    elif data.get("kind") == "interrupted":
                        last_interrupted = e.id
                        test_turn = data.get("test_turn")
                if done:
                    self._resumed.add(story.id)
                    continue
                stage = str(story.status)
                graceful = last_status == 0 or last_interrupted > last_status
                # only this shutdown's note orders: not one of an earlier boot
                if last_interrupted <= max(last_status, last_resumed):
                    test_turn = None
                noted.append(
                    (
                        (0, test_turn) if test_turn is not None else (1, story.updated_at),
                        story,
                    )
                )
                record_event(
                    db,
                    story.id,
                    "note",
                    {
                        "kind": "resumed_after_restart",
                        "stage": stage,
                        "boot_id": self._boot_id,
                        "graceful": graceful,
                    },
                )
                db.add(
                    StoryNote(
                        story_id=story.id,
                        body=f"resumed after restart ({stage})",
                        author="fubala",
                    )
                )
                self._resumed.add(story.id)
            now = utcnow()
            noted.sort(key=lambda pair: pair[0])
            for i, (_, story) in enumerate(noted):
                if story.resumed_turn is None:
                    story.resumed_turn = now + timedelta(microseconds=i)
                    db.add(story)

    def _on_pool_change(self) -> None:
        self._drain_wake.set()
        self._publish_slot_states()

    async def drain(self, deadline_s: float) -> None:
        """Stop starting work, let rounds that hold a slot finish (up to
        `deadline_s`), then leave one `interrupted` note on each story still
        in flight. Status is untouched: orphan pickup resumes it."""
        self._draining = True
        self._model_pool.paused = True
        self._test_pool.paused = True
        # the order for the test slot, kept across the restart
        test_order = self._test_pool.holders() + self._test_pool.waiting()
        # the memory batch is not worth waiting for: its run ends interrupted
        if self._memory_batch_task is not None:
            self._memory_batch_task.cancel()
        # a post-merge run is restartable: kill it now rather than hold the
        # drain (and its test slot) for the whole deadline
        for pid, task in list(self._postmerge_tasks.items()):
            if not task.done():
                self._postmerge_interrupted.add(pid)
                await asyncio.to_thread(procs.kill_story, f"postmerge:{pid}")
                await asyncio.to_thread(procs.kill_story, f"postmerge-{pid}")

        def _busy() -> bool:
            return bool(
                [s for s in self._model_pool.holders() if s != memory_batch.HOLDER]
                or self._test_pool.holders()
                or any(not f.done() for f, _ in self._sweeps_inflight.values())
            )

        async def _wait_idle() -> None:
            while _busy():
                self._drain_wake.clear()
                if not _busy():
                    break
                await self._drain_wake.wait()

        try:
            await asyncio.wait_for(_wait_idle(), deadline_s)
        except TimeoutError:
            log.warning("drain deadline of %.1fs passed with work in flight", deadline_s)
        test_order += [s for s in self._test_pool.waiting() if s not in test_order]
        ids = sorted(self._running)
        if not ids:
            return
        with session_scope(self.engine) as db:
            for sid in ids:
                story = db.get(Story, sid)
                if story is None:
                    continue
                record_event(
                    db,
                    sid,
                    "note",
                    {
                        "kind": "interrupted",
                        "stage": str(getattr(story.status, "value", story.status)),
                        "boot_id": self._boot_id,
                        **(
                            {"test_turn": test_order.index(sid)}
                            if sid in test_order
                            else {}
                        ),
                    },
                )

    async def stop(self) -> None:
        raw = os.environ.get("FUBALA_DRAIN_SECONDS", "120")
        try:
            drain_s = float(raw)
        except ValueError:
            log.warning("FUBALA_DRAIN_SECONDS=%r is not a number; using 120", raw)
            drain_s = 120.0
        if drain_s > 0:
            await self.drain(drain_s)
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                # cancellation is the expected exit path for the runner loop
                log.debug("runner loop cancelled during shutdown")
        if self._memory_batch_task is not None and not self._memory_batch_task.done():
            self._memory_batch_task.cancel()
            await asyncio.wait([self._memory_batch_task], timeout=2.0)
        # a sweep stuck in a Gitea call must not hold shutdown
        self._gitea_pool.shutdown(wait=False, cancel_futures=True)
        # in-flight pipelines should not outlive the server either
        for task in [
            *self._tasks.values(),
            *self._conflict_tasks.values(),
            *self._postmerge_tasks.values(),
        ]:
            task.cancel()
        # every subprocess tree this server spawned dies with it — a task
        # cancel only interrupts the coroutine; the blocked worker thread and
        # its child process group keep running without this
        # off the loop and bounded: pod deletions are blocking kube API calls
        close_deadline = time.monotonic() + pods.SHUTDOWN_CLOSE_DEADLINE_S
        try:
            await asyncio.to_thread(procs.kill_all)
        except Exception:  # noqa: BLE001 - shutdown must always proceed
            log.exception("killing tracked process groups failed")
        # kill_all already reached the pods through the procs hook; this also
        # covers executors whose pod was never registered as live
        await asyncio.to_thread(
            pods.close_executors_bounded,
            [
                ex
                for ex in (*self._executors.values(), *self._conflict_executors.values())
                if not ex._closed
            ],
            max(0.0, close_deadline - time.monotonic()),
        )
        self._executors.clear()
        self._conflict_executors.clear()
        if self._tasks:
            try:
                await asyncio.wait(list(self._tasks.values()), timeout=2.0)
            except Exception as e:  # pragma: no cover - defensive
                log.debug("waiting for pipeline tasks during shutdown failed: %s", e)
        self._tasks.clear()
        # a stopped runner is inert; keep it steppable by tests that use
        # stop() as a hard-off and then call _tick directly
        self._draining = False
        self._model_pool.paused = False
        self._test_pool.paused = False
        if procs._REPORTER == self._report_proc_cleanup:
            procs.set_reporter(None)
        if self._watchdog_q is not None:
            bus.unsubscribe(self._watchdog_q)
            self._watchdog_q = None

    async def cancel(self, story_id: str) -> bool:
        """Abort an in-flight pipeline task. Returns True when a task was
        found and cancelled, False when there was nothing to cancel (the
        story was an orphan — e.g. resumed after a restart — or already done).

        The bounded wait matters: the verify command and the git calls run
        synchronously, so the task can only observe the interrupt at its next
        await point. Killing the story's process groups FIRST is what makes
        that wait short: SIGTERM is non-blocking, so a verify that is parked in
        `communicate()` sees the child die immediately and the task finishes
        inside the 5s window instead of riding out its full timeout. We give
        up after 5s and let the pipeline's own guards (`_finish` no-ops unless
        the story is still in flight) make any late writes harmless; the wip
        commit that follows in the endpoint is best-effort (a lock held by the
        dying task must not fail the cancel)."""
        task = self._tasks.get(story_id)
        self._devnode_wait_drop(story_id)
        self._running.discard(story_id)
        self._tasks.pop(story_id, None)
        self._attempts.pop(story_id, None)
        self._watchdog_floor.pop(story_id, None)
        self._prompt_tokens.pop(story_id, None)
        self._gated.discard(story_id)
        self._executor_errors.pop(story_id, None)
        self._review_wait_noted.pop(story_id, None)
        executor = self._executors.pop(story_id, None)
        if executor is not None:
            self._close_executor(executor)
        # the story's subprocess trees (verify, run_command, headless) start
        # dying NOW — before the task cancel, so the blocked worker thread can
        # observe the death instead of waiting out the verify timeout
        try:
            killed = procs.kill_story(story_id)
        except Exception:  # noqa: BLE001 - cancel must never fail on cleanup
            killed = 0
            log.exception("killing process groups for story %s failed", story_id)
        if killed:
            log.info("cancel: killed %d process group(s) for story %s", killed, story_id)
        if task is None or task.done():
            return False
        task.cancel()
        try:
            # never a bare await: a stuck subprocess would hang the endpoint
            done, _pending = await asyncio.wait([task], timeout=5.0)
            _ = done
        except asyncio.CancelledError:
            # the endpoint itself was cancelled — the task still got the
            # interrupt, and its finally blocks clean up _running/_tasks
            raise
        return True

    def tick_liveness(self) -> tuple[datetime | None, float]:
        """(time of the last COMPLETED tick, observed poll interval) — the
        raw material for /health's stall bound. Pure in-memory: the route must
        never touch the DB, or health would hang exactly when the DB is
        locked, which is the situation it exists to expose."""
        return self._last_tick_at, self._tick_interval

    async def _loop(self) -> None:
        """The scheduler heartbeat. Nothing in this coroutine may escape:
        the task created in start() is never recreated, so one unhandled
        exception kills scheduling for the life of the process while HTTP
        keeps answering (the 26 Oct incident: load_settings sat OUTSIDE the
        try, a 'database is locked' from it escaped, and the board froze for
        three hours).

        Every iteration — settings load, poll sleep, tick — happens inside
        the guard. A locked database retries with backoff (one poll interval,
        doubling, capped) instead of dying; any other exception is logged and
        the loop continues. load_settings stays INSIDE the loop on purpose:
        settings are live-tunable without a restart.

        The heartbeat stamp is written only after a tick COMPLETES — backoff
        and failed ticks deliberately do not stamp, so a loop that is alive
        but not making progress reads as stalled (that is the signal /health
        and the board banner carry), never as healthy."""
        lock_backoff = 0.0  # 0 = healthy cadence; else seconds until retry
        while True:
            ticked = False
            try:
                if lock_backoff > 0.0:
                    await asyncio.sleep(lock_backoff)
                settings = load_settings(self.engine)
                interval = float(settings["story_poll_interval"])
                # the observed interval feeds the stall bounds: 3x it (2-min
                # floor) on /health's banner flag, 10x it (10-min floor) on
                # /health/live's dead-loop verdict
                self._tick_interval = interval
                if lock_backoff == 0.0:
                    await asyncio.sleep(interval)
                self._test_pool.resize(int(settings["test_slots"]))
                await self._tick(int(settings["model_slots"]))
                ticked = True
            except Exception as exc:  # scheduler must never die
                if _is_locked_db(exc):
                    # one poll interval first, doubling, capped — never fatal
                    lock_backoff = (
                        min(self._tick_interval, SCHEDULER_LOCK_BACKOFF_CAP)
                        if lock_backoff == 0.0
                        else min(lock_backoff * 2.0, SCHEDULER_LOCK_BACKOFF_CAP)
                    )
                    log.warning(
                        "scheduler tick hit a locked database; "
                        "retrying in %.2fs",
                        lock_backoff,
                    )
                else:
                    log.exception("story scheduler tick failed")
            if ticked:
                lock_backoff = 0.0
                self._last_tick_at = utcnow()

    async def _reconcile_failed(self) -> None:
        """Self-heal FAILED stories whose branch actually merged (sweep).

        Runs on every scheduler tick alongside _poll_landing, with the same
        LAND_POLL_MIN_INTERVAL spacing of Gitea calls per process. Only push
        projects with complete PR config are swept; _reconcile_one_failed
        carries every gate and never raises. A story the sweep cannot prove
        stays failed — that is the contract, not an error.
        """
        now = time.monotonic()
        if self._next_reconcile_sweep and now < self._next_reconcile_sweep:
            return
        self._next_reconcile_sweep = now + LAND_POLL_MIN_INTERVAL
        await self._sweep_off_loop(
            "reconcile", self._reconcile_failed_sync, RECONCILE_SWEEP_CAP
        )

    def _reconcile_failed_sync(self) -> None:
        with session_scope(self.engine) as db:
            failed = db.exec(
                select(Story).where(Story.status == StoryStatus.FAILED)
            ).all()
            for story in failed:
                try:
                    _reconcile_one_failed(db, story)
                except Exception:  # noqa: BLE001 - one story never sinks the sweep
                    log.exception("reconcile sweep failed for story %s", story.id)

    async def _live_check(self) -> None:
        """Mark landed stories live and record each repo's live state (sweep).

        Spaced like the reconcile sweep; reads k8s and local git, and asks the forge
        about unreported run-id tags."""
        now = time.monotonic()
        if self._next_live_check and now < self._next_live_check:
            return
        self._next_live_check = now + LAND_POLL_MIN_INTERVAL
        await self._sweep_off_loop("live", self._live_check_sync, RECONCILE_SWEEP_CAP)

    def _live_check_sync(self) -> None:
        from . import live

        with session_scope(self.engine) as db:
            for project in db.exec(select(Project)).all():
                live.check_live(db, project)

    async def _push_round(self, story_id: str) -> None:
        """Put the story's head on the remote. Never raises, never changes the
        status."""
        await asyncio.to_thread(self._push_round_sync, story_id)

    def _push_round_sync(self, story_id: str) -> None:
        try:
            self._push_round_once(story_id)
        except Exception:  # noqa: BLE001 - a push must never break a run
            log.exception("round push of story %s failed", story_id)

    def _push_round_once(self, story_id: str) -> None:
        from .forge import project_push_env

        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None or (story.kind or StoryKind.CODE) != StoryKind.CODE:
                return
            project = db.get(Project, story.project_id) if story.project_id else None
            root = (project.root if project else None) or load_settings(self.engine).get(
                "project_root"
            )
            if not root:
                return
            repo = (
                db.get(Repo, project.primary_repo_id)
                if project and project.primary_repo_id
                else None
            )
            if repo is not None:
                db.expunge(repo)
            env: dict[str, str] | None = None
            env_error = ""
            try:
                env = project_push_env(project) if project is not None else None
            except forge_errors.PullRequestError as e:
                env_error = str(e)
            # unreviewed code never goes onto a branch with a PR
            on_pr = (
                story.pr_index is not None
                or story.train_batch_id
                or story.status == StoryStatus.LANDING
            )
            ref = f"fubala{'-wip' if on_pr else ''}/{story_id}"
            known = {story.pushed_sha} if story.pushed_sha else set()
            events = [
                json.loads(row or "{}")
                for row in db.exec(
                    select(StoryEvent.data)
                    .where(StoryEvent.story_id == story_id, StoryEvent.kind == "branch_push")
                    .order_by(StoryEvent.id)
                ).all()
            ]
        head = ""
        try:
            wt = workspaces.worktree_path(root, story_id)
            if wt.exists():
                if workspaces.merge_in_progress(wt):
                    return
                head = workspaces.worktree_head(wt)
            else:
                head = workspaces.branch_head(root, story_id)
            if not head or head == self._undoable.get(story_id):
                return
            if not workspaces.has_origin(root):
                log.info("story %s: no origin remote, round not pushed", story_id)
                return
        except workspaces.WorkspaceError as e:
            log.info("story %s: round not pushed: %s", story_id, e)
            return
        same_ref = [e for e in events if e.get("ref") == ref]
        last = same_ref[-1] if same_ref else {}
        if last.get("ok") and last.get("head") == head:
            return
        known.update(e.get("head") for e in events if e.get("ok"))
        error = env_error
        if repo is not None and not repo.write_allowed:
            if last.get("head") == head:
                return
            error = f"push refused: repo {repo.name} is read-only (write_allowed=false)"
        if not error:
            try:
                workspaces.push_round(root, story_id, ref, head, known, repo, env)
            except workspaces.WorkspaceError as e:
                error = str(e)
        error = redact_secrets(error)
        if error:
            # a push that keeps failing is one event per ref, head and error;
            # only since the last success: the sweep reads the newest event
            for event in reversed(events):
                if event.get("ok"):
                    break
                if (event.get("ref"), event.get("head"), event.get("error")) == (ref, head, error):
                    return
        with session_scope(self.engine) as db:
            record_event(
                db,
                story_id,
                "branch_push",
                {"ok": not error, "ref": ref, "head": head, "error": error or None},
            )
            if error and (not events or events[-1].get("ok")):
                db.add(
                    StoryNote(
                        story_id=story_id,
                        body=f"push of {head} to {ref} failed: {error}",
                        author="fubala",
                    )
                )

    async def _retry_round_pushes(self) -> None:
        """Deliver heads whose newest push failed (sweep)."""
        now = time.monotonic()
        if self._next_push_sweep and now < self._next_push_sweep:
            return
        self._next_push_sweep = now + PUSH_SWEEP_INTERVAL
        await self._sweep_off_loop("push", self._retry_round_pushes_sync, RECONCILE_SWEEP_CAP)

    def _retry_round_pushes_sync(self) -> None:
        with session_scope(self.engine) as db:
            rows = db.exec(
                select(StoryEvent.story_id, StoryEvent.data)
                .join(Story, Story.id == StoryEvent.story_id)
                .where(StoryEvent.kind == "branch_push", Story.status.not_in(finish.FINAL))
                .order_by(StoryEvent.id)
            ).all()
        newest = {story_id: data for story_id, data in rows}
        for story_id, data in newest.items():
            if not json.loads(data or "{}").get("ok"):
                self._push_round_sync(story_id)

    def _index_memory_sync(self) -> None:
        if memory_index.index_batch(self.engine) < memory_index.BATCH:
            memory_index.tidy(self.engine)
            self._next_memory_index = time.monotonic() + MEMORY_IDLE_WAIT

    def _accept_landings_sync(self) -> None:
        if memory_capture.accept_landings(self.engine) < memory_capture.LANDING_PAGE:
            self._memory_landings_done = True

    def _start_memory_batch(self) -> None:
        """Its own task, which the tick never awaits."""
        task = self._memory_batch_task
        if (
            self.engine.dialect.name == "postgresql"
            and not self._draining
            and (task is None or task.done())
            and time.monotonic() >= self._next_memory_batch
        ):
            self._memory_batch_task = asyncio.create_task(self._memory_batch())

    async def _memory_batch(self) -> None:
        self._next_memory_batch = time.monotonic() + memory_batch.CHECK_INTERVAL
        try:
            settings = await asyncio.to_thread(load_settings, self.engine)
            per_day = int(settings["memory_batch_runs_per_day"])
            due = await asyncio.to_thread(memory_batch.due, self.engine, per_day)
            model = settings["memory_model"]
            if not due or not model or self._hold_for(model):
                return
            _, unusable = await asyncio.to_thread(self.registry.resolve_usable, model)
            target = None if unusable else self._claude_code_target(model)
            if target is None or not target[1]:
                return
            if not self._model_pool.try_acquire(memory_batch.HOLDER):
                self._next_memory_batch = 0.0  # still due: the next tick tries again
                return
            try:
                cap = int(settings["memory_weekly_token_cap"])
                await memory_batch.run(self.engine, target, model, cap)
            except memory_batch.CapReached as e:
                if self._memory_cap_logged != e.week:
                    self._memory_cap_logged = e.week
                    log.warning("memory batch stopped: %s", e)
            finally:
                self._model_pool.release(memory_batch.HOLDER)
        except Exception:  # noqa: BLE001 - the batch must never hurt the scheduler
            log.exception("memory batch failed")

    async def _sweep_off_loop(
        self, name: str, fn: Callable[[], None], cap: float
    ) -> None:
        """Run a blocking sweep (sync urllib / git) on the dedicated pool under
        a wall-clock cap, so a hanging Gitea can never block the event loop.

        While the previous run of the same sweep is still alive (a thread
        stuck in DNS cannot be killed) the new one is skipped. On the cap the
        caller just returns; the next tick retries."""
        prev = self._sweeps_inflight.get(name)
        if prev is not None and not prev[0].done():
            log.warning(
                "%s sweep still running since %.0fs ago",
                name,
                time.monotonic() - prev[1],
            )
            return
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(self._gitea_pool, fn)
        self._sweeps_inflight[name] = (fut, time.monotonic())

        def _retrieve(f: asyncio.Future[Any]) -> None:
            # a sweep that outlives its cap must not log "never retrieved"
            if not f.cancelled():
                f.exception()

        fut.add_done_callback(_retrieve)
        fut.add_done_callback(lambda _f: self._drain_wake.set())
        try:
            # shield: the cap abandons the wait, not the tracked future
            await asyncio.wait_for(asyncio.shield(fut), cap)
        except TimeoutError:
            log.warning("%s sweep exceeded %.0fs; retrying on a later tick", name, cap)

    async def _proc_sweep(self) -> None:
        """Kill orphaned Fubala subprocess groups (see app.procs).

        Gated by a monotonic timer (FUBALA_PROC_SWEEP_INTERVAL, default 600s)
        because a /proc scan of every process on the host is not free, and the
        sweep must not run on every tick. Runs in a thread — it is pure sync
        /proc walking plus signals, and the loop has other work. Marked groups
        owned by a story currently running on this server are spared; that
        running set is snapshotted BEFORE the scan so a story picked up during
        the scan keeps its own children alive.
        """
        now = time.monotonic()
        if self._next_proc_sweep and now < self._next_proc_sweep:
            return
        self._next_proc_sweep = now + procs.sweep_interval()
        try:
            await asyncio.to_thread(procs.sweep, set(self._running))
        except Exception:  # noqa: BLE001 - the sweep must never kill the tick
            log.exception("orphaned-process sweep failed")
        try:
            # Succeeded/Failed pods left by the watchdog or the deadline too
            await asyncio.wait_for(
                asyncio.to_thread(pods.sweep_pods, set(self._running)), 30.0
            )
        except Exception:  # noqa: BLE001
            log.exception("worker pod sweep failed")

    async def _retention_sweep(self) -> None:
        """Daily retention of the data volume (app/retention.py), in a plain
        thread: a long size walk must never hold a `_gitea_pool` slot."""
        now = time.monotonic()
        if now < self._next_retention:
            return
        if self._retention_fut is not None and not self._retention_fut.done():
            return
        self._next_retention = now + RETENTION_INTERVAL
        running = set(self._running)

        def _run() -> None:
            try:
                from . import retention

                settings = load_settings(self.engine)
                if settings["retention_enabled"]:
                    retention.sweep(self.engine, settings, running)
            except Exception:  # noqa: BLE001 - the sweep must never reach the tick
                log.exception("retention sweep failed")

        self._retention_fut = asyncio.ensure_future(asyncio.to_thread(_run))

    async def _pod_heartbeat(self) -> None:
        """Touch the heartbeat of every live worker pod (their PID 1 exits
        when it goes 900s stale, so a dead backend cannot strand a pod)."""
        now = time.monotonic()
        if now < self._next_pod_beat:
            return
        self._next_pod_beat = now + pods.HEARTBEAT_EVERY
        if not self._executors and not self._conflict_executors:
            return
        try:
            await asyncio.to_thread(pods.heartbeat_all)
        except Exception:  # noqa: BLE001
            log.exception("worker pod heartbeat failed")

    async def _poll_landing(self) -> None:
        """Watch push+PR stories in `landing` until the PR actually merges.

        Runs on every scheduler tick (story_poll_interval) with a minimum
        spacing of LAND_POLL_MIN_INTERVAL between Gitea calls per process.
        All state lives on the Story row (pr_index/pushed_sha/land_state),
        so a restart resumes exactly where it left off.

        merged            -> done (error cleared)
        state closed, not merged -> back to the human gate with the reason
        mergeable False twice (consecutive polls) -> merge conflict at gate
        failed combined status on the PR head sha -> gate with the description

        Also sweeps gate rows parked there by a `land failed:` bounce: when
        their PR merged anyway (someone clicked merge in Gitea), the story
        closes as done — incident 6a438b3d. Non-merged rows are untouched.

        Every transition is a status event + bus publish, mirroring
        routers/stories._commit_and_publish (commit first, publish after).
        """
        now = time.monotonic()
        if self._next_land_poll and now < self._next_land_poll:
            return
        self._next_land_poll = now + LAND_POLL_MIN_INTERVAL
        await self._sweep_off_loop("land", self._poll_landing_sync, LAND_SWEEP_CAP)

    def _poll_landing_sync(self) -> None:
        with session_scope(self.engine) as db:
            landing = db.exec(
                select(Story)
                .where(
                    Story.status == StoryStatus.LANDING,
                    Story.pr_index.is_not(None),
                    # merge-train members are judged on their BATCH by the
                    # train tick, never on their own (batch) PR fields here
                    Story.train_batch_id.is_(None),
                )
                # oldest first: the oldest story needing the land turn
                # (_land_turn) in a sweep takes it
                .order_by(Story.created_at, Story.id)
            ).all()
            for story in landing:
                try:
                    _watch_one_landing(db, story)
                except Exception:  # noqa: BLE001 - one story never sinks the sweep
                    log.exception("landing poll failed for story %s", story.id)
            gated = db.exec(
                select(Story).where(
                    Story.status == StoryStatus.HUMAN_REVIEW,
                    Story.pr_index.is_not(None),
                    Story.error.startswith("land failed:"),
                    # NOT LIKE drops NULL rows, hence the IS NULL arm
                    or_(
                        Story.land_state.is_(None),
                        ~Story.land_state.startswith("approving:"),
                    ),
                )
            ).all()
            for story in gated:
                try:
                    _watch_one_gate_landing(db, story)
                except Exception:  # noqa: BLE001 - one story never sinks the sweep
                    log.exception("gate land poll failed for story %s", story.id)
            self._resume_approving(db)

    def _resume_approving(self, db: Session) -> None:
        """Finish push-delivery approves cut off by a restart: human_review
        rows with a stale `approving:` stamp. The sweep commits the next
        attempt number itself before calling the helper, so the cap holds
        even when the helper raises at once."""
        from fastapi import HTTPException

        from .routers import stories as stories_router  # noqa: PLC0415

        rows = db.exec(
            select(Story).where(
                Story.status == StoryStatus.HUMAN_REVIEW,
                Story.land_state.startswith("approving:"),
            )
        ).all()
        cutoff = utcnow().replace(tzinfo=UTC) - timedelta(seconds=120)
        for story in rows:
            sid = story.id
            try:
                stamp = stories_router._approving_stamp(story.land_state)
                if stamp is None or stamp[0] > cutoff:
                    continue
                if sid in stories_router._APPROVES_IN_FLIGHT:
                    continue
                _, n, by = stamp
                project = db.get(Project, story.project_id) if story.project_id else None
                if project is None or (
                    project.delivery or ProjectDelivery.MERGE
                ) != ProjectDelivery.PUSH:
                    story.land_state = None
                    db.add(story)
                    record_event(
                        db,
                        sid,
                        "note",
                        {"reason": "approve resume skipped: project does not use push delivery"},
                    )
                    db.commit()
                    continue
                if n >= 4:
                    self._give_up_approve(db, story, "attempt budget used up by a crashed resume")
                    continue
                story.land_state = f"approving:{as_utc_iso(utcnow())}:{n + 1}:{by or ''}"
                db.add(story)
                db.commit()
                try:
                    stories_router._deliver_push(
                        db, story, StoryStatus.HUMAN_REVIEW, project, by, attempt=n + 1
                    )
                except Exception as e:  # noqa: BLE001 - HTTPException included
                    reason = e.detail if isinstance(e, HTTPException) else str(e)
                    db.rollback()
                    story = db.get(Story, sid)
                    if story is None or story.status != StoryStatus.HUMAN_REVIEW:
                        continue
                    if n + 1 >= 4:
                        self._give_up_approve(db, story, str(reason))
                        continue
                    msg = f"resumed approve failed (attempt {n + 1}): {reason}"
                    log.warning("story %s: %s", sid, msg)
                    record_event(db, sid, "note", {"reason": msg})
                    db.commit()
            except Exception:  # noqa: BLE001 - one story never sinks the sweep
                db.rollback()
                log.exception("approve resume failed for story %s", sid)

    @staticmethod
    def _give_up_approve(db: Session, story: Story, reason: str) -> None:
        story.land_state = None
        db.add(story)
        record_event(
            db,
            story.id,
            "note",
            {"reason": f"resumed approve gave up after 3 attempts: {reason}"},
        )
        db.commit()

    def _train_ci_gate(self) -> bool:
        """True while a merge-train batch has CI pending: no pickups. Logs
        once per batch on hold and once per batch when the cap lifts it."""
        from . import train as train_module

        try:
            with session_scope(self.engine) as db:
                held = train_module.train_ci_pickup_hold(db)
                expired = [
                    (b.id, b.pr_index)
                    for b in train_module.train_ci_hold_expired(
                        db, train_module.TRAIN_CI_PICKUP_HOLD_S
                    )
                ]
                held_info = (held.id, held.pr_index) if held is not None else None
        except Exception:  # noqa: BLE001 - the hold must never kill the tick
            log.exception("train CI hold check failed")
            return False
        for batch_id, pr_index in expired:
            if batch_id not in self._train_ci_expired_logged:
                self._train_ci_expired_logged.add(batch_id)
                log.warning(
                    "train CI hold lifted after %ss: batch %s PR #%s never reported",
                    train_module.TRAIN_CI_PICKUP_HOLD_S,
                    batch_id,
                    pr_index,
                )
        if held_info is None:
            return False
        if held_info[0] not in self._train_ci_hold_logged:
            self._train_ci_hold_logged.add(held_info[0])
            log.info(
                "holding pickups: train CI pending on batch %s PR #%s",
                held_info[0],
                held_info[1],
            )
        return True

    async def _wait_for_train_ci(self, story_id: str) -> None:
        """Block a pipeline verify while a train batch's CI runs."""
        from . import train as train_module

        announced = False
        try:
            while True:
                with session_scope(self.engine) as db:
                    held = train_module.train_ci_hold(db)
                    info = (held.id, held.pr_index) if held is not None else None
                if info is None:
                    return
                if not announced:
                    announced = True
                    bus.publish(
                        "story_log",
                        {
                            "story_id": story_id,
                            "text": f"[verify] waiting for train CI batch "
                            f"{info[0][:8]} PR #{info[1]}\n",
                        },
                    )
                    with session_scope(self.engine) as db:
                        record_event(
                            db,
                            story_id,
                            "note",
                            {"waiting_for_train_ci": True, "pr_index": info[1]},
                        )
                self._set_watchdog_floor(story_id, train_module.TRAIN_CI_HOLD_CAP_S)
                await asyncio.sleep(self._tick_interval)
        finally:
            if announced:
                self._clear_watchdog_floor(story_id)

    async def _tick(self, model_slots: int) -> None:
        # the pool size is re-read every tick; shrinking never interrupts a
        # holder, it only blocks new grants
        self._model_pool.resize(model_slots)
        if self._draining:
            await self._pod_heartbeat()
            return
        # Push+PR stories in `landing` are watched BEFORE pickup: they hold
        # no slot, and a busy board must still land merged PRs.
        try:
            await self._poll_landing()
        except Exception:  # noqa: BLE001 - the poller must never kill the tick
            log.exception("landing poller failed")
        try:
            await self._pickup_conflict_rounds()
        except Exception:  # noqa: BLE001 - the pickup must never kill the tick
            log.exception("conflict round pickup failed")
        try:
            await self._park_landing_orphans()
        except Exception:  # noqa: BLE001 - the sweep must never kill the tick
            log.exception("landing orphan sweep failed")

        # Failed stories whose branch actually merged self-heal here, under
        # the same conditions as the landing poller.
        try:
            await self._reconcile_failed()
        except Exception:  # noqa: BLE001 - the sweep must never kill the tick
            log.exception("failed-reconcile sweep failed")

        try:
            await self._live_check()
        except Exception:  # noqa: BLE001 - the sweep must never kill the tick
            log.exception("live check sweep failed")

        try:
            await self._retry_round_pushes()
        except Exception:  # noqa: BLE001 - the sweep must never kill the tick
            log.exception("push retry sweep failed")

        # Merge trains: flush forming batches past their window and judge the
        # open batch PRs. Like the poller, this runs before pickup — a batch
        # PR merging must still land its members.
        try:
            from . import train as train_module

            def _train_sync() -> None:
                with session_scope(self.engine) as db:
                    train_module.train_tick(db)

            await self._sweep_off_loop("train", _train_sync, TRAIN_SWEEP_CAP)
        except Exception:  # noqa: BLE001 - the train must never kill the tick
            log.exception("merge train tick failed")

        # Review cadence: file the review story once enough commits landed.
        try:
            now = time.monotonic()
            if now >= self._next_review_check:
                self._next_review_check = now + review_trigger.REVIEW_CHECK_INTERVAL
                await self._sweep_off_loop(
                    "review",
                    lambda: review_trigger.check_all(self.engine),
                    REVIEW_SWEEP_CAP,
                )
            elif review_trigger.has_dirty():
                # drained inside the sweep: a skipped sweep keeps the ids for the next tick
                await self._sweep_off_loop(
                    "review",
                    lambda: review_trigger.check_all(
                        self.engine, only=review_trigger.drain_dirty()
                    ),
                    REVIEW_SWEEP_CAP,
                )
        except Exception:  # noqa: BLE001 - the check must never kill the tick
            log.exception("review trigger check failed")

        # Scheduled stories: file one story per due schedule. The first tick
        # after boot does the catch-up for firings missed while down.
        try:
            now = time.monotonic()
            if now >= self._next_schedule_check:
                self._next_schedule_check = now + schedules.FIRE_CHECK_INTERVAL
                await self._sweep_off_loop(
                    "schedules",
                    lambda: schedules.fire_due(self.engine, utcnow()),
                    REVIEW_SWEEP_CAP,
                )
        except Exception:  # noqa: BLE001 - the check must never kill the tick
            log.exception("schedule firing check failed")

        # Memory search index: one batch per tick until it has caught up.
        try:
            if (
                self.engine.dialect.name == "postgresql"
                and time.monotonic() >= self._next_memory_index
            ):
                await self._sweep_off_loop(
                    "memory", self._index_memory_sync, MEMORY_SWEEP_CAP
                )
        except Exception:  # noqa: BLE001 - the index must never kill the tick
            log.exception("memory index sweep failed")

        # Memory sources: all facts hourly; without git right after a change.
        try:
            prev = self._sweeps_inflight.get("memory_sources")
            if self.engine.dialect.name == "postgresql" and (prev is None or prev[0].done()):
                full = time.monotonic() >= self._next_memory_sources
                if full:
                    self._next_memory_sources = time.monotonic() + MEMORY_SOURCES_INTERVAL
                if full or memory_sources.pending():
                    await self._sweep_off_loop(
                        "memory_sources",
                        lambda: memory_sources.sweep(self.engine, git=full),
                        MEMORY_SWEEP_CAP,
                    )
        except Exception:  # noqa: BLE001 - the sweep must never kill the tick
            log.exception("memory source sweep failed")

        # Landings captured as candidates become current, one page per tick.
        try:
            if self.engine.dialect.name == "postgresql" and not self._memory_landings_done:
                await self._sweep_off_loop(
                    "memory_landings", self._accept_landings_sync, MEMORY_SWEEP_CAP
                )
        except Exception:  # noqa: BLE001 - the step must never kill the tick
            log.exception("memory landing step failed")

        # Memory candidates from the recorded events.
        try:
            if (
                self.engine.dialect.name == "postgresql"
                and time.monotonic() >= self._next_memory_capture
            ):
                self._next_memory_capture = time.monotonic() + memory_capture.INTERVAL
                await self._sweep_off_loop(
                    "memory_capture",
                    lambda: memory_capture.sweep(self.engine),
                    MEMORY_SWEEP_CAP,
                )
        except Exception:  # noqa: BLE001 - the capture must never kill the tick
            log.exception("memory capture sweep failed")

        # Repeated rejections become a proposed lesson.
        try:
            if (
                self.engine.dialect.name == "postgresql"
                and time.monotonic() >= self._next_memory_repeats
            ):
                self._next_memory_repeats = time.monotonic() + memory_repeats.INTERVAL
                await self._sweep_off_loop(
                    "memory_repeats",
                    lambda: memory_repeats.sweep(self.engine),
                    MEMORY_SWEEP_CAP,
                )
        except Exception:  # noqa: BLE001 - the sweep must never kill the tick
            log.exception("memory repeat sweep failed")

        self._start_memory_batch()

        # Waiting queue: move stories whose end date passed back to wait_then.
        try:
            await self._sweep_off_loop(
                "wait_queue",
                lambda: wait_queue.release_due(self.engine, utcnow()),
                REVIEW_SWEEP_CAP,
            )
        except Exception:  # noqa: BLE001 - the sweep must never kill the tick
            log.exception("wait queue release failed")

        try:
            self._start_post_merge_runs()
        except Exception:  # noqa: BLE001 - the step must never kill the tick
            log.exception("post-merge run start failed")

        self._stamp_slot_waiters()
        self._note_long_slot_waits()
        self._watchdog_drain()
        await self._watchdog_sweep()
        await self._proc_sweep()
        await self._retention_sweep()
        await self._pod_heartbeat()
        if self._train_ci_gate():
            return
        with session_scope(self.engine) as db:
            # executing stories (base_ref set) continue their coder pipeline;
            # queued stories start the spec pipeline (or re-execute if a
            # previous run got as far as creating the worktree). in_progress/
            # ai_review are normally owned by an in-flight task (excluded via
            # _running) — but after a restart they are orphans and get resumed:
            # the stage guards inside the pipeline route them to the right step.
            # external stories are owned by whoever claimed them: the
            # scheduler never picks them up, not even as restart orphans
            # (in_progress external stories sit in this very candidate set).
            # NULL-safe on purpose — rows written before the execution column
            # existed must keep behaving as internal.
            # prune dev-node waits that ended some other way (unqueue, cancel,
            # park, block, delete, new dependency). Provider holds, freezes and
            # disabled projects keep the entry: the story keeps its place.
            for sid in list(self._devnode_wait_since):
                if sid in self._running:
                    continue
                waiter = db.get(Story, sid)
                if (
                    waiter is None
                    or waiter.status not in (StoryStatus.QUEUED, StoryStatus.AI_REVIEW)
                    or not self._deps_met(db, waiter)
                ):
                    self._devnode_wait_drop(sid)
            candidates = self._candidate_stories(db)
            # effective-executor routing: a story with no override inherits
            # Project.executor, so a queued story in an external project
            # must wait for a claim instead of being picked up here. Resolved
            # read-time on every tick — toggling the project takes effect
            # immediately, including for stories queued before the flip.
            projects = db.exec(select(Project)).all()
            executors = {
                p.id: (p.executor or StoryExecution.INTERNAL) for p in projects
            }
            disabled = {p.id for p in projects if p.enabled is False}
            frozen_cycles = review_freeze.frozen_project_cycles(db)
            all_candidates = candidates
            candidates = [
                s
                for s in candidates
                if self._pickup_allowed(db, s, executors, disabled, frozen_cycles)
            ]
            allowed = {s.id for s in candidates}
            for s in all_candidates:
                if s.id not in allowed:
                    self._stop_start_clock(db, s)
            now = time.monotonic()
            self._backoff = {
                sid: slot for sid, slot in self._backoff.items() if slot[0] > now
            }
            self._prune_provider_holds()
            self._hold_logged = {
                sid: logged
                for sid, logged in self._hold_logged.items()
                if logged[0] in self._provider_holds
            }
            restart_waits = self._persisted_retry_waits(
                db,
                [
                    s.id
                    for s in candidates
                    if s.status == StoryStatus.QUEUED and s.id not in self._attempts
                ],
            )
            eligible = []
            for s in candidates:
                if s.id in self._running:
                    continue
                if not self._pickup_ready(db, s, restart_waits):
                    self._stop_start_clock(db, s)
                elif s.id not in self._backoff or self._backoff[s.id][0] <= now:
                    eligible.append(s)
            # fairness split: non-queued candidates are restart orphans
            # (in_progress/ai_review/executing not in _running) — they keep
            # priority and resume promptly: those with a resumed_turn urgent
            # first, then by turn, the others in updated_at order. Queued
            # stories are ranked by fair_order_key (cost-aware,
            # starvation-bounded) so a steady stream of cheap stories cannot
            # starve an expensive one, then re-ordered inside each project
            # by urgent and epic rank (order_queued). Orphans always outrank
            # fresh work.
            orphans = [
                s for s in eligible if s.status != StoryStatus.QUEUED
            ]
            now_q = utcnow()
            waiting = order_queued(
                db, [s for s in eligible if s.status == StoryStatus.QUEUED], now_q
            )
            # scheduled stories: one per project at a time, so a queued one
            # waits while another runs and only the first launches per tick
            scheduled_held = schedules.scheduled_holds(all_candidates, waiting)
            for s in waiting:
                if s.id in scheduled_held:
                    self._stop_start_clock(db, s)
            ordered = sorted(
                orphans,
                key=lambda s: (0, s.priority != StoryPriority.URGENT, _as_utc(s.resumed_turn))
                if s.resumed_turn is not None
                else (1, False, _as_utc(s.updated_at)),
            ) + [
                s for s in waiting if s.id not in scheduled_held
            ]
            # every eligible story starts a task, in this order; the tasks
            # then queue on the slot pools (a request queues the moment it
            # asks, so this order is also the first-slot order)
            launches: list[tuple[dict[str, Any], bool]] = []
            pickup_settings = load_settings(self.engine)
            held_executing: list[tuple[str, str]] = []
            for story in ordered:
                self._backoff.pop(story.id, None)
                prev = story.status
                is_coder = _routes_to_coder(story, prev)
                held_before = (story.error or "").startswith(_TEST_QUEUE_PREFIX)
                queue_hold = self._test_queue_hold(story, pickup_settings)
                if queue_hold is not None:
                    self._stop_start_clock(db, story)
                    # updated_at stays: it sets the pickup order
                    if story.error != queue_hold:
                        story.error = queue_hold
                        db.add(story)
                        if not held_before:
                            record_event(db, story.id, "note", {"test_queue_hold": queue_hold})
                        bus.publish("story", {"story": story_payload(story)})
                    continue
                if held_before:
                    story.error = None
                    db.add(story)
                if prev == StoryStatus.AI_REVIEW:
                    # orphan resumed mid-review: keep the status so the stage
                    # guards skip finished work (coder -> code review, spec ->
                    # ai review) instead of re-running from the top
                    log.debug("resuming orphan story %s already in ai_review", story.id)
                else:
                    story.status = (
                        StoryStatus.EXECUTING if is_coder else StoryStatus.IN_PROGRESS
                    )
                routed_note: dict[str, Any] | None = None
                pinned = story.model
                model, reason, message = self._resolve_pickup_model(story)
                if model is None:
                    # a routing problem, not a story failure: revert to the
                    # previous status, leave it queued with the reason on
                    # story.error (written only when the text changes, so
                    # ticks don't spam events) and try the NEXT candidate.
                    story.status = prev
                    self._stop_start_clock(db, story)
                    if story.error != message:
                        story.error = message
                        story.updated_at = utcnow()
                        db.add(story)
                        data = {"routing_error": message}
                        if pinned is not None:
                            data.update(model=pinned, reason=reason)
                        record_event(db, story.id, "note", data)
                        bus.publish("story", {"story": story_payload(story)})
                    if pinned is None:
                        log.warning("story %s stays queued: %s", story.id, message)
                    else:
                        log.warning(
                            "story %s stays queued: model %s unusable (%s): %s",
                            story.id,
                            pinned,
                            reason,
                            message,
                        )
                    continue
                story.model = model
                if pinned is None:
                    record_event(
                        db,
                        story.id,
                        "note",
                        {"routed": model, "source": "default_model"},
                    )
                elif reason is not None:
                    # the note is the only place the old name survives:
                    # story.model is overwritten (the replacement sticks)
                    routed_note = {"routed": model, "replaced": pinned, "reason": reason}
                    log.warning(
                        "story %s model %s unusable (%s): rerouted to %s",
                        story.id,
                        pinned,
                        reason,
                        model,
                    )
                if routed_note is not None:
                    record_event(db, story.id, "note", routed_note)
                # provider usage-limit hold: a story whose provider is held
                # waits in its previous status (same revert pattern as the
                # routing problems above). Every code-stage pickup is held,
                # because the code stage always runs on the CLI since
                # 0cd02bff; headless-executor stories stay held at every
                # stage. A one-model hold gates every stage on that model.
                hold = self._pickup_hold(story, pickup_settings, executors)
                if hold is not None:
                    hold_key, hold_until, _ = hold
                    provider_id, _, held_model = hold_key.partition("/")
                    message = (
                        f"model {hold_key}" if held_model else f"provider {provider_id}"
                    ) + f" limited until {hold_until.strftime('%Y-%m-%d %H:%M UTC')}"
                    story.status = prev
                    self._stop_start_clock(db, story)
                    # a story that would go back to spec keeps its status
                    if prev == StoryStatus.EXECUTING and _routes_to_coder(
                        story, StoryStatus.QUEUED
                    ):
                        held_executing.append((story.id, hold[2]))
                    if story.error != message:
                        story.error = message
                        story.updated_at = utcnow()
                        db.add(story)
                        record_event(
                            db,
                            story.id,
                            "note",
                            {
                                "provider_hold": message,
                                "provider_id": provider_id,
                                **({"model": held_model} if held_model else {}),
                                "until": hold_until.isoformat(),
                            },
                        )
                        bus.publish("story", {"story": story_payload(story)})
                    # once per story per hold, not every tick
                    if self._hold_logged.get(story.id) != (hold_key, hold_until):
                        self._hold_logged[story.id] = (hold_key, hold_until)
                        log.info("story %s stays queued: %s", story.id, message)
                    continue
                self._hold_logged.pop(story.id, None)
                if prev == StoryStatus.AI_REVIEW and story.id in self._devnode_wait_since:
                    # a review that waited in place: no status event, and the
                    # wait entry stays until the gate passes
                    launches.append((story_payload(story), is_coder))
                    continue
                if prev == StoryStatus.QUEUED and story.startable_since is None:
                    story.startable_since = utcnow()
                    db.add(story)
                if prev == StoryStatus.QUEUED and (
                    story.id in self._devnode_wait_since
                    or (
                        (story.resumed_turn is not None or past_start_limit(story, utcnow()))
                        and story.id not in self._silent_ungated
                    )
                ):
                    # re-pickup inside a dev-node wait, past the start wait
                    # limit, or with a restart turn: invisible to the board,
                    # and still a waiter for the others until the gate passes
                    story.status = StoryStatus.QUEUED
                    self._silent_pickup.add(story.id)
                    launches.append((story_payload(story), is_coder))
                    continue
                self._silent_pickup.discard(story.id)
                self._silent_ungated.discard(story.id)
                story.error = None
                story.updated_at = utcnow()
                db.add(story)
                record_event(db, story.id, "status", {"from": prev, "to": story.status})
                launches.append((story_payload(story), is_coder))
            self._note_long_start_waits(db, all_candidates)
        for story_id, reason in held_executing:
            # a finished round would be discarded by a requeue
            if not (
                self._resumed_coder_round_done(story_id)
                or self._resumed_turn_cap(story_id)
                or self._resumed_suite_wait(story_id)
            ):
                self._requeue_for_rate_limit(story_id, reason, classification="rate_limit")
        if not launches:
            return
        for payload, is_coder_run in launches:
            self._launch(payload, is_coder_run)

    # -- the start clock (Story.startable_since) -------------------------

    @staticmethod
    def _stop_start_clock(db: Session, story: Story) -> None:
        """A queued story that cannot be picked up collects no waiting time."""
        if story.status == StoryStatus.QUEUED and story.startable_since is not None:
            story.startable_since = None
            db.add(story)

    def _clear_start_clock(self, story_id: str) -> None:
        """The run really starts: its start wait is over."""
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is not None and story.startable_since is not None:
                story.startable_since = None
                db.add(story)

    def _note_long_start_waits(self, db: Session, stories: list[Story]) -> None:
        """One `start_wait_long` note per start wait past SLOT_WAIT_LIMIT_S."""
        now = utcnow()
        for story in stories:
            if story.status != StoryStatus.QUEUED or not past_start_limit(story, now):
                continue
            started = _as_utc(story.startable_since)
            since = started.isoformat()
            if self._start_wait_noted.get(story.id) == since:
                continue
            self._start_wait_noted[story.id] = since
            # after a restart the memory is empty: ask the events
            notes = db.exec(
                select(StoryEvent.data).where(
                    StoryEvent.story_id == story.id, StoryEvent.kind == "note"
                )
            ).all()
            if any(
                data.get("kind") == "start_wait_long" and data.get("since") == since
                for data in map(json.loads, notes)
            ):
                continue
            record_event(
                db,
                story.id,
                "note",
                {
                    "kind": "start_wait_long",
                    "wait_s": round((now - started).total_seconds(), 3),
                    "limit_s": SLOT_WAIT_LIMIT_S,
                    "since": since,
                },
            )

    # -- pickup conditions (shared by _tick and the fallback gate) -------

    @staticmethod
    def _candidate_stories(db: Session) -> list[Story]:
        return db.exec(
            select(Story)
            .where(
                Story.status.in_(
                    [
                        StoryStatus.QUEUED,
                        StoryStatus.IN_PROGRESS,
                        StoryStatus.EXECUTING,
                        StoryStatus.AI_REVIEW,
                    ]
                ),
                or_(Story.kind.is_(None), Story.kind != StoryKind.TASK),
                or_(
                    Story.execution.is_(None),
                    Story.execution == StoryExecution.INTERNAL,
                    # headless stories are server-run too: same scheduler,
                    # same slots — only the CODE stage differs
                    Story.execution == StoryExecution.HEADLESS,
                ),
            )
            .order_by(Story.updated_at)
        ).all()

    @staticmethod
    def _pickup_allowed(
        db: Session,
        story: Story,
        executors: dict[str, str],
        disabled: set[str],
        frozen_cycles: dict[str, set[str] | None] | None = None,
    ) -> bool:
        return (
            effective_execution(story, executors.get(story.project_id))
            in (StoryExecution.INTERNAL, StoryExecution.HEADLESS)
            # a disabled project gets no new pickups; orphaned and
            # in-flight stories still resume
            and not (story.status == StoryStatus.QUEUED and story.project_id in disabled)
            # soft freeze: queued normal code stories wait behind an
            # open review cycle; non-queued candidates are never filtered
            and not review_freeze.is_frozen(db, story, frozen_cycles)
        )

    def _pickup_ready(self, db: Session, story: Story, retry_waits: set[str]) -> bool:
        return (
            story.id not in retry_waits
            and self._deps_met(db, story)
            and self._story_refs_ready(db, story)
        )

    def _resolve_pickup_model(self, story: Story) -> tuple[str | None, str | None, str]:
        """(model to run on, why the story's own model is unusable, why there
        is no model). Writes nothing."""
        if story.model is None:
            # no model: settings default_model, else the first usable
            # claude-max model
            try:
                wanted = self.registry.story_default_model(load_settings(self.engine))
                if wanted is None:
                    raise UnknownModelError(
                        "no default model: set default_model or enable a "
                        "usable claude-max model"
                    )
                resolved, why = self.registry.resolve_usable(wanted)
                if resolved is None or why is not None:
                    raise UnknownModelError(
                        f"default model {wanted} is unusable: {why or 'unknown model'}"
                    )
            except UnknownModelError as e:
                return None, None, str(e)
            return resolved.canonical, None, ""
        # the story carries a model (routed earlier or pinned by an
        # operator): KEEP it unless it is unusable right now. This is what
        # makes an infrastructure failure non-destructive — the retry reruns
        # on the same model instead of being silently re-routed to whatever
        # is cheapest.
        _, reason = self.registry.resolve_usable(story.model)
        if reason is None:
            return story.model, None, ""
        # Unusable. Re-route to the default model (there is no tier to use as
        # a floor); park when that is missing, unusable or the same model.
        wanted = self.registry.story_default_model(load_settings(self.engine))
        if wanted is None:
            return None, reason, "no default model to replace it"
        if wanted == story.model:
            return None, reason, f"default model {wanted} is the unusable model"
        replacement, why = self.registry.resolve_usable(wanted)
        if replacement is None or why is not None:
            return (
                None,
                reason,
                f"default model {wanted} is unusable: {why or 'unknown model'}",
            )
        return replacement.canonical, reason, ""

    def _could_be_picked_up(self, db: Session, story: Story) -> bool:
        """True when the tick could pick this queued story up now. `_running`
        and `_backoff` are left out on purpose: a normal waiter is in one of
        them between retries and must keep its turn. `story` is expunged, so
        nothing set on it here is persisted."""
        db.expunge(story)
        project = db.get(Project, story.project_id) if story.project_id else None
        executors = {story.project_id: (project and project.executor) or StoryExecution.INTERNAL}
        disabled = {story.project_id} if project and project.enabled is False else set()
        if not self._pickup_allowed(db, story, executors, disabled):
            return False
        if not self._pickup_ready(db, story, self._persisted_retry_waits(db, [story.id])):
            return False
        if self._test_queue_hold(story, load_settings(self.engine)) is not None:
            return False
        if story.schedule_id and schedules.scheduled_holds(
            self._candidate_stories(db), [story]
        ):
            return False
        model, _, _ = self._resolve_pickup_model(story)
        if model is None:
            return False
        story.model = model
        story.status = (
            StoryStatus.EXECUTING
            if _routes_to_coder(story, story.status)
            else StoryStatus.IN_PROGRESS
        )
        return self._pickup_hold(story, load_settings(self.engine), executors) is None

    def _launch(self, payload: dict[str, Any], is_coder_run: bool) -> None:
        bus.publish("story", {"story": payload})
        self._running.add(payload["id"])
        if is_coder_run:
            # the executor object only: its pod is created inside the run's
            # first granted model slot (_coder_slot), never here
            executor = self._make_executor(payload["id"], asyncio.get_running_loop())
            if executor is not None:
                self._executors[payload["id"]] = executor
        # stamp at launch so a run that hasn't emitted its first event yet is
        # never falsely stale (the watchdog measures silence from here)
        self._last_event[payload["id"]] = time.monotonic()
        if is_coder_run:
            task = asyncio.create_task(self._run_coder(payload["id"]))
        else:
            task = asyncio.create_task(self._run_story(payload["id"]))
        # keep the handle: cancel() needs it, and a fire-and-forget task that
        # raises would otherwise surface only as an unretrieved exception
        self._tasks[payload["id"]] = task

    # -- pipeline ------------------------------------------------------

    @staticmethod
    def _close_executor(executor: pods.PodExecutor) -> None:
        """Delete the run's pod off-thread: the API call may block and the
        callers are async stop paths or a finally block."""
        threading.Thread(target=executor.close, daemon=True).start()

    def _make_executor(
        self, story_id: str, loop: asyncio.AbstractEventLoop
    ) -> pods.PodExecutor | None:
        """The verify executor for a run that was just picked up (None =
        in-process). Never raises: a pod problem must not stop the pickup.

        Verify runs in a worker thread and `bus.publish` is not thread-safe
        (asyncio.Queue.put_nowait), so everything the executor emits goes
        through `loop.call_soon_threadsafe`."""
        self._executor_errors.pop(story_id, None)
        try:
            settings = load_settings(self.engine)
            mode = str(settings.get("run_executor") or "in_process")
            if mode not in ("verify", "pod"):
                return None

            def story_log(text: str) -> None:
                loop.call_soon_threadsafe(
                    bus.publish, "story_log", {"story_id": story_id, "text": text}
                )

            def progress(chunk: str) -> None:
                loop.call_soon_threadsafe(
                    bus.publish,
                    "story_progress",
                    {"story_id": story_id, "kind": "verify_output", "data": {"text": chunk}},
                )

            def on_devnode_wait(started: bool) -> None:
                loop.call_soon_threadsafe(
                    self._devnode_wait_start if started else self._devnode_wait_end,
                    story_id,
                )

            def on_pod_event(kind: str, data: dict[str, Any]) -> None:
                # written on the worker thread, not scheduled on the loop: the
                # loop can run a task step before a scheduled callback (3.14),
                # which would put pod_deleted after the story's next event
                self._pod_note(story_id, kind, data)

            return pods.build_executor(
                mode,
                story_id,
                settings,
                story_log=story_log,
                on_output=progress,
                on_devnode_wait=on_devnode_wait,
                on_pod_event=on_pod_event,
            )
        except pods.PodUnavailable as e:
            self._executor_errors[story_id] = str(e)
            return None
        except Exception as e:  # noqa: BLE001 - pod mode waits, verify runs in-process
            log.exception("building the worker pod executor for %s failed", story_id)
            self._executor_errors[story_id] = f"{type(e).__name__}: {e}"
            return None

    def _discard_run(self, story_id: str) -> None:
        """Idempotent teardown of one run's bookkeeping. Guarded by task
        identity: a cancelled run that lingers past its 5s bounded wait must
        not clobber the registration of a run that was relaunched in the
        meantime (that would hide it from `_running` and let the next tick
        re-enter it — duplicate coders)."""
        owner = self._tasks.get(story_id)
        if owner is not None and owner is not asyncio.current_task():
            return  # a newer run owns this story id now
        self._tasks.pop(story_id, None)
        pods.release_fallback(story_id)
        self._gated.discard(story_id)
        self._executor_errors.pop(story_id, None)
        self._drop_phase(story_id)
        if story_id in self._silent_pickup:
            self._silent_pickup.discard(story_id)
            self._silent_ungated.add(story_id)
            self._devnode_wait_drop(story_id)
            log.warning("silent run of story %s ended without reaching the gate", story_id)
        self._running.discard(story_id)
        self._resumed.discard(story_id)
        self._last_event.pop(story_id, None)
        self._watchdog_floor.pop(story_id, None)
        executor = self._executors.pop(story_id, None)
        if executor is not None:
            self._close_executor(executor)
        if self._refs.pop(story_id, None) is not None:
            story_refs.cleanup(story_id, self.engine)
        # terminal exits only: a requeue (attempt>0 in _backoff) keeps its
        # count so max_provider_retries can bind; a finished/failed/cancelled
        # story drops it so a later manual re-queue starts at attempt 1
        if story_id not in self._backoff:
            self._attempts.pop(story_id, None)
            self._review_wait_noted.pop(story_id, None)

    def _handle_gateway_error(self, story_id: str, e: GatewayError) -> None:
        """Route a provider failure by its classification: rate limits requeue
        unbounded, server errors / timeouts requeue capped, context-too-large
        fails at once (the identical request would fail identically), infra
        fails with its prefix, anything else is a plain failure. The raw
        provider facts ride on the resulting status event."""
        error = str(e)
        kind = classify_provider_error(e)
        facts = _provider_facts(e, kind, self._prompt_tokens.get(story_id))
        if kind == "infra" and _is_billing_error(e):
            provider_id = (e.model or "").split("/", 1)[0]
            self._fail_infrastructure(
                story_id,
                f"provider {provider_id} billing/credit error: {error}",
                facts=facts,
                note_extra={"provider_id": provider_id, "billing": True},
            )
        elif kind == "infra":
            self._fail_infrastructure(story_id, error, facts=facts)
        elif kind == "context_too_large":
            self._fail(story_id, f"context too large: {error}", facts=facts)
        elif (
            kind == "hard"
            and e.model
            and headless_exec.UNRECOGNIZED_MODEL_MARKER in error.lower()
        ):
            # probable Max limit: the helper requeues or fails itself
            self._handle_unrecognized_model(story_id, e.model, error)
        elif kind == "hard":
            self._fail(story_id, error, facts=facts)
        else:
            if kind == "rate_limit":
                reason = "rate limit"
                model_ref = self._model_limit_ref(story_id, error, e.model)
                if model_ref:
                    # a one-model limit: hold that model only, never the provider
                    self.set_provider_hold(
                        model_ref,
                        utcnow() + headless_exec.CLAUDE_LIMIT_DEFAULT_WAIT,
                        error,
                    )
                elif headless_exec.CLAUDE_LIMIT_RE.search(error):
                    now = utcnow()
                    reset_at = headless_exec.parse_claude_reset(
                        error, now
                    ) or now + timedelta(hours=1)
                    for provider_id in self._limit_hold_provider_ids(story_id, e):
                        self.set_provider_hold(provider_id, reset_at, error)
            elif not _has_provider_facts(e):
                reason = "error"  # legacy string-only wording
            else:
                reason = "server error" if kind == "server_error" else "timeout"
            self._requeue_for_rate_limit(
                story_id, error, reason=reason, classification=kind, facts=facts
            )

    async def _run_story(self, story_id: str) -> None:
        try:
            await self._generate_spec(story_id)
            await self._run_ai_review(story_id)
        except _HeadlessRequeued:
            # a spec session in the worker pod: already requeued (fallback cap
            # full, pod lost) or failed as infrastructure; nothing further runs
            return
        except GatewayError as e:
            self._handle_gateway_error(story_id, e)
        except Exception as e:  # noqa: BLE001 - story must land in failed, not vanish
            log.exception("story %s crashed the runner", story_id)
            self._fail(story_id, f"{type(e).__name__}: {e}")
        finally:
            self._discard_run(story_id)

    async def _fallback_gate(self, story_id: str) -> bool:
        """False when the run was bounced back to the queue because the
        backend node already carries worker_fallback_parallel runs. Only
        applies in-cluster (NODE_NAME set). The deferred phase notes are
        written when the gate passes and dropped when it does not."""
        passed = await self._fallback_gate_check(story_id)
        if passed:
            self._clear_start_clock(story_id)
            self._flush_phase(story_id)
        else:
            self._drop_phase(story_id)
        return passed

    def _pod_mode(self) -> bool:
        return str(load_settings(self.engine).get("run_executor") or "") == "pod"

    def _pod_reason(self, story_id: str) -> str:
        """Why the run of a story has no usable worker pod."""
        executor = self._executors.get(story_id)
        return (
            getattr(executor, "unavailable_reason", None)
            or self._executor_errors.get(story_id)
            or "no worker pod executor"
        )

    def _wait_for_pod(self, story_id: str, cause: str | None = None) -> None:
        note = redact_secrets(f"{POD_WAIT_PREFIX}: {cause or self._pod_reason(story_id)}")
        self._requeue_fallback_wait(story_id, 0, note=note)

    @staticmethod
    def _pod_wait_cause(e: pods.FallbackCapFull) -> str:
        return str(getattr(e, "note", None) or e).removeprefix(f"{POD_WAIT_PREFIX}: ")

    def _requeue_verify_wait(self, story_id: str, e: pods.FallbackCapFull) -> None:
        if story_id in self._executor_errors:
            self._wait_for_pod(story_id)
        else:
            self._requeue_fallback_wait(story_id, 0, note=getattr(e, "note", None))

    async def _fallback_gate_check(self, story_id: str) -> bool:
        pod_mode = self._pod_mode()
        if pod_mode:
            executor = self._executors.get(story_id)
            if executor is None or getattr(executor, "disabled", False):
                self._wait_for_pod(story_id)  # never an in-process slot
                return False
        if not pods.backend_node():
            self._devnode_wait_end(story_id)
            return self._commit_pickup(story_id)
        cap = pods.fallback_cap(load_settings(self.engine))
        aged_id, caller_aged = self._aged_waiter_ahead(story_id)
        if aged_id is not None:
            self._requeue_fallback_wait(story_id, cap, past_limit=aged_id)
            return False
        # past the limit itself, with no older one ahead: urgent ones wait
        waiting_for = None if caller_aged else self._urgent_fallback_waiter_ahead(story_id)
        if waiting_for is not None:
            # an urgent story that could run now goes first: no pod and no
            # claim for the caller
            self._requeue_fallback_wait(story_id, cap, waiting_for=waiting_for)
            return False
        executor = self._executors.get(story_id)
        kube = None
        if executor is not None:
            try:
                await asyncio.to_thread(executor.prepare)
                self._devnode_wait_end(story_id)
                # placed on a dev node, or claimed on the backend node
                return self._commit_pickup(story_id)
            except pods.FallbackCapFull as e:
                self._requeue_fallback_wait(story_id, cap, note=getattr(e, "note", None))
                return False
            except pods.PodUnavailable as e:
                if pod_mode:
                    self._wait_for_pod(story_id, str(e))
                    return False
                # in-process from here on
            kube = executor._kube
        if await asyncio.to_thread(pods.try_claim_fallback, story_id, cap, kube):
            self._devnode_wait_end(story_id)
            return self._commit_pickup(story_id)
        self._requeue_fallback_wait(story_id, cap)
        return False

    def _aged_waiter_ahead(self, story_id: str) -> tuple[str | None, bool]:
        """(the id of the first queued story past the start wait limit, or with
        a `resumed_turn`, that goes before the caller; whether the caller is one
        of those itself). Such a story could be picked up now and its project is
        below `max_slots`; it goes before a caller that is neither, or one with
        a greater `fair_order_key` (restart turns first, then urgent, then the
        longest wait)."""
        now = utcnow()
        with session_scope(self.engine) as db:
            me = db.get(Story, story_id)
            caller_aged = me is not None and (
                me.resumed_turn is not None or past_start_limit(me, now)
            )
            mine = fair_order_key(me, now) if caller_aged else None
            others = db.exec(
                select(Story)
                .where(
                    Story.status == StoryStatus.QUEUED,
                    or_(
                        Story.startable_since.is_not(None),
                        Story.resumed_turn.is_not(None),
                    ),
                    Story.id != story_id,
                )
            ).all()
            # keys up front: _could_be_picked_up expunges the story
            aged = sorted(
                (
                    (fair_order_key(s, now), s)
                    for s in others
                    if s.resumed_turn is not None or past_start_limit(s, now)
                ),
                key=lambda pair: pair[0],
            )
            for key, other in aged:
                other_id, project_id = other.id, other.project_id
                if mine is not None and key > mine:
                    break
                project = db.get(Project, project_id) if project_id else None
                if (
                    project is not None
                    and project.max_slots is not None
                    and self._model_pool._held(project_id, (story_id, other_id))
                    >= project.max_slots
                ):
                    continue
                if self._could_be_picked_up(db, other):
                    return other_id, caller_aged
        return None, caller_aged

    def _urgent_fallback_waiter_ahead(self, story_id: str) -> str | None:
        """The id of the longest-waiting urgent story that waits (status
        queued) for a fallback slot, could be picked up now and goes before
        the caller: the caller is normal, or the other started waiting
        earlier. None when there is no such story."""
        others = sorted(
            (since, k) for k, since in self._devnode_wait_since.items() if k != story_id
        )
        if not others:
            return None
        with session_scope(self.engine) as db:
            me = db.get(Story, story_id)
            caller_urgent = me is not None and me.priority == StoryPriority.URGENT
            mine = self._devnode_wait_since.get(story_id)
            for since, other_id in others:
                if caller_urgent and (mine is None or since >= mine):
                    break
                other = db.get(Story, other_id)
                if (
                    other is not None
                    and other.priority == StoryPriority.URGENT
                    and other.status == StoryStatus.QUEUED
                    and self._could_be_picked_up(db, other)
                ):
                    return other_id
        return None

    def _commit_pickup(self, story_id: str) -> bool:
        """Record the one queued -> in_progress|executing event of a silent
        pickup once the gate passed. False when the story was moved meanwhile."""
        if story_id not in self._silent_pickup:
            return True
        self._silent_pickup.discard(story_id)
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None or story.status != StoryStatus.QUEUED:
                return False
            if review_freeze.is_frozen(db, story):
                return False  # stays queued, no event
            story.status = (
                StoryStatus.EXECUTING if _routes_to_coder(story, StoryStatus.QUEUED)
                else StoryStatus.IN_PROGRESS
            )
            story.error = None
            story.updated_at = utcnow()
            db.add(story)
            record_event(
                db, story_id, "status",
                {"from": StoryStatus.QUEUED, "to": story.status},
            )
            payload = story_payload(story)
        bus.publish("story", {"story": payload})
        return True

    def _requeue_fallback_wait(
        self,
        story_id: str,
        cap: int,
        note: str | None = None,
        waiting_for: str | None = None,
        past_limit: str | None = None,
    ) -> None:
        """Back to `queued` with a fixed short backoff; never counts as a
        provider attempt or a pod loss. A story in `ai_review` keeps its status
        (a requeue would run the coder or spec writer again): the run ends and
        the tick picks it up again after the backoff."""
        entry_statuses = (
            StoryStatus.IN_PROGRESS,
            StoryStatus.AI_REVIEW,
            StoryStatus.EXECUTING,
        )
        key, wait_note = ("quota", note) if note else ("cap", None)
        if note and note.startswith(POD_WAIT_PREFIX):
            key = _pod_wait_key(note)
        if waiting_for is not None:
            key = f"urgent:{waiting_for}"
            wait_note = f"waiting behind urgent story {waiting_for}"
        if past_limit is not None:
            key = f"aged:{past_limit}"
            wait_note = f"waiting behind story {past_limit}, past the start wait limit"
            with Session(self.engine) as db:
                ahead = db.get(Story, past_limit)
                if ahead is not None and ahead.resumed_turn is not None:
                    key = f"restart:{past_limit}"
                    wait_note = f"waiting behind story {past_limit}, started before a restart"
        note = wait_note or f"waiting: dev node full or absent, fallback cap {cap}"
        payload = None
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            in_review = story is not None and story.status == StoryStatus.AI_REVIEW
            if in_review:
                self._backoff[story_id] = (
                    time.monotonic() + FALLBACK_WAIT_SECONDS,
                    self._attempts.get(story_id, 0),
                )
                self._devnode_wait_since.setdefault(story_id, utcnow())
                if self._review_wait_noted.get(story_id) != _pod_wait_key(note):
                    self._review_wait_noted[story_id] = _pod_wait_key(note)
                    record_event(db, story_id, "note", {"note": note, "feedback": False})
                    db.add(StoryNote(story_id=story_id, body=note, author="fubala"))
                    payload = story_payload(story)
        if in_review:
            if payload is not None:
                bus.publish("story", {"story": payload})
                log.info("story %s %s", story_id, note)
            return
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            silent = (
                story is not None
                and story_id in self._silent_pickup
                and story.status == StoryStatus.QUEUED
            )
        if silent:
            # silent put-back: nothing to write, the story never left queued
            self._silent_pickup.discard(story_id)
            self._backoff[story_id] = (
                time.monotonic() + FALLBACK_WAIT_SECONDS,
                self._attempts.get(story_id, 0),
            )
            known = story_id in self._devnode_wait_since
            self._devnode_wait_start(story_id, wait_note)
            if self._devnode_wait_reason.get(story_id) != key:
                self._devnode_wait_reason[story_id] = key
                # the put-back itself is invisible: say why it still waits
                with session_scope(self.engine) as db:
                    record_event(db, story_id, "note", {"note": note, "feedback": False})
                    if known:
                        db.add(StoryNote(story_id=story_id, body=note, author="fubala"))
                    payload = story_payload(db.get(Story, story_id))
                bus.publish("story", {"story": payload})
            return
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None or story.status not in entry_statuses:
                return
            self._backoff[story_id] = (
                time.monotonic() + FALLBACK_WAIT_SECONDS,
                self._attempts.get(story_id, 0),
            )
            prev = story.status
            story.status = StoryStatus.QUEUED
            story.error = None
            story.updated_at = utcnow()
            db.add(story)
            record_event(
                db,
                story_id,
                "status",
                {"from": prev, "to": StoryStatus.QUEUED, "note": note, "fallback_cap_wait": True},
            )
            payload = story_payload(story)
        # a new entry writes its own note; an older one needs the urgent reason
        known = story_id in self._devnode_wait_since
        self._devnode_wait_start(story_id, wait_note)
        behind = waiting_for or past_limit
        if known and behind is not None and self._devnode_wait_reason.get(story_id) != key:
            with session_scope(self.engine) as db:
                db.add(StoryNote(story_id=story_id, body=note, author="fubala"))
        self._devnode_wait_reason[story_id] = key
        bus.publish("story", {"story": payload})
        log.info("story %s %s (fallback cap %d)", story_id, note, cap)

    def _devnode_wait_start(self, story_id: str, note: str | None = None) -> None:
        if story_id in self._devnode_wait_since:
            return
        now = utcnow()
        self._devnode_wait_since[story_id] = now
        with session_scope(self.engine) as db:
            db.add(
                StoryNote(
                    story_id=story_id,
                    body=note or f"waiting for a dev-node slot since {now:%H:%M}Z",
                    author="fubala",
                )
            )

    def _devnode_wait_end(self, story_id: str) -> None:
        self._devnode_wait_reason.pop(story_id, None)
        since = self._devnode_wait_since.pop(story_id, None)
        if since is None:
            return
        minutes = round((utcnow() - since).total_seconds() / 60)
        with session_scope(self.engine) as db:
            db.add(
                StoryNote(
                    story_id=story_id,
                    body=f"got a dev-node slot after {minutes} min",
                    author="fubala",
                )
            )

    def _devnode_wait_drop(self, story_id: str) -> None:
        self._devnode_wait_since.pop(story_id, None)
        self._devnode_wait_reason.pop(story_id, None)

    def _note_exec_return(self, story_id: str, reason: str) -> None:
        self._exec_return_reason[story_id] = reason

    async def _run_coder(self, story_id: str) -> None:
        cancelled = limited = False
        try:
            # the fallback gate (worker pod / backend-node claim) runs inside
            # the first coder round's model slot: see _coder_slot
            await self._execute_story(story_id)
            if self._undoable.pop(story_id, None):
                await self._push_round(story_id)
            await self._run_code_review(story_id)
            with Session(self.engine) as db:
                left = db.get(Story, story_id)
                stuck = (
                    left is not None
                    and left.status == StoryStatus.EXECUTING
                    and story_id not in self._silent_pickup
                )
            if stuck:
                # a silent return left the story in executing with no run: fail
                # it instead of letting the next tick pick it up again forever
                reason = self._exec_return_reason.pop(
                    story_id, "_execute_story returned without a recorded reason"
                )
                log.warning("story %s: _execute_story returned without a run: %s", story_id, reason)
                self._fail(story_id, f"resume found no live run: {reason}")
        except asyncio.CancelledError:
            cancelled = True
            raise
        except _LimitRequeued:
            # the branch moves were undone: a push now could replace the
            # remote branch with the older head. Coder work is already pushed.
            limited = True
        except _HeadlessRequeued:
            # already requeued with backoff by the headless path; nothing
            # further may run for this attempt
            return
        except workspaces.WorkspaceError as e:
            self._fail(story_id, str(e))
        except GatewayError as e:
            self._handle_gateway_error(story_id, e)
        except Exception as e:  # noqa: BLE001
            log.exception("story %s crashed the coder", story_id)
            self._fail(story_id, f"{type(e).__name__}: {e}")
        finally:
            self._undoable.pop(story_id, None)
            if not cancelled and not limited:
                await self._push_round(story_id)
            self._exec_return_reason.pop(story_id, None)
            self._discard_run(story_id)

    def _watchdog_drain(self) -> None:
        """Non-blocking drain of the watchdog's bus subscription: every
        story_log / story_progress event refreshes that run's timestamp.
        (Drain-time stamping underestimates freshness by at most one poll
        interval — negligible against 15 minutes.)"""
        q = self._watchdog_q
        if q is None:
            return
        while True:
            try:
                raw = q.get_nowait()
            except asyncio.QueueEmpty:
                return
            try:
                msg = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if msg.get("kind") not in WATCHDOG_ACTIVITY_KINDS:
                continue
            data = msg.get("data") or {}
            story_id = data.get("story_id")
            # only in-flight runs matter: stamping a story that already
            # finished (its last events can still be sitting in the queue at
            # drain time) would leave an entry nothing ever pops
            if (
                isinstance(story_id, str)
                and story_id
                and story_id in self._running
            ):
                self._last_event[story_id] = time.monotonic()

    def _set_watchdog_floor(self, story_id: str, bound_s: float) -> None:
        """Spare a run from the watchdog until bound_s + WATCHDOG_PHASE_MARGIN.

        For phases that are silent on the bus BY DESIGN but bounded on the
        wall clock (the verify subprocess, tool-invoked verifies, guarded
        tool calls, the headless CODE run): the phase surfaces its own
        outcome — rc, timeout, tool error — before this floor expires, so a
        cancellation here would kill a healthy run (the 27 Oct incident:
        850-900s verifies vs a 900s watchdog). The effective limit becomes
        max(WATCHDOG_TIMEOUT, bound + margin). Callers MUST clear in a
        finally; _discard_run and cancel pop leftovers as belt and braces."""
        self._watchdog_floor[story_id] = time.monotonic() + bound_s + WATCHDOG_PHASE_MARGIN

    def _clear_watchdog_floor(self, story_id: str) -> None:
        """Drop the floor and restart the silence clock: the floored phase was
        bus-silent by design, so _last_event is stale by the whole phase. Left
        alone, a sweep landing before the next event (the verify result is
        stored after the clear) reads the run as hung and requeues it."""
        self._watchdog_floor.pop(story_id, None)
        if story_id in self._running:
            self._last_event[story_id] = time.monotonic()

    async def _watchdog_sweep(self) -> None:
        """Cancel in-flight runs whose event stream has been silent for
        WATCHDOG_TIMEOUT and requeue them. Runs before the max_parallel early
        return so a hung run occupying a slot is checked even at full
        parallelism — otherwise the board would deadlock behind it.

        A run floored by _set_watchdog_floor (inside a phase with its own
        wall-clock bound) is skipped until the floor expires; after that the
        plain silence check applies unchanged. Unguarded phases (gateway
        streaming, agent rounds) are never floored — killing a hung stream
        there is the watchdog's primary job."""
        now = time.monotonic()
        for story_id in list(self._running):
            last = self._last_event.get(story_id)
            if last is None or now - last < WATCHDOG_TIMEOUT:
                continue
            if now < self._watchdog_floor.get(story_id, 0):
                continue
            log.warning(
                "watchdog: story %s stream silent for %.0fs — cancelling run",
                story_id,
                now - last,
            )
            await self.cancel(story_id)
            self._requeue_hung(story_id)

    def _requeue_hung(self, story_id: str) -> None:
        """Watchdog counterpart of _requeue_for_rate_limit, minus backoff: the
        run was hung, not throttled, so the next tick picks it straight back
        up."""
        entry_statuses = (
            StoryStatus.IN_PROGRESS,
            StoryStatus.AI_REVIEW,
            StoryStatus.EXECUTING,
        )
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None or story.status not in entry_statuses:
                self._last_event.pop(story_id, None)
                return
            prev = story.status
            story.status = StoryStatus.QUEUED
            story.error = None
            story.updated_at = utcnow()
            db.add(story)
            record_event(
                db,
                story_id,
                "status",
                {
                    "from": prev,
                    "to": StoryStatus.QUEUED,
                    "note": "watchdog: stream hung, requeued",
                },
            )
            payload = story_payload(story)
        bus.publish("story", {"story": payload})
        self._last_event.pop(story_id, None)
        log.info("watchdog: story %s requeued after hung stream", story_id)

    def _still_this_run(self, story_id: str, executor: pods.PodExecutor) -> bool:
        """False once cancel() took the story over: it drops the executor and
        the running mark before it closes the pod."""
        return self._executors.get(story_id) is executor and story_id in self._running

    def _pod_lost_requeues(self, story_id: str) -> int:
        """Pod-loss requeues so far, counted from the status events so the
        count survives a restart."""
        return self._status_flag_count(story_id, "pod_lost_requeue")

    def _persisted_retry_waits(self, db: Session, story_ids: list[str]) -> set[str]:
        """Of these stories, the ones whose newest status event carries a
        `retry_at` still in the future (one query). Missing or unparseable
        values do not block."""
        if not story_ids:
            return set()
        newest = (
            select(func.max(StoryEvent.id))
            .where(StoryEvent.kind == "status", StoryEvent.story_id.in_(story_ids))
            .group_by(StoryEvent.story_id)
        )
        rows = db.exec(
            select(StoryEvent.story_id, StoryEvent.data).where(StoryEvent.id.in_(newest))
        ).all()
        now = utcnow()
        waiting: set[str] = set()
        for sid, raw in rows:
            try:
                data = json.loads(raw or "{}")
                retry_at = datetime.fromisoformat(data["retry_at"])
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=UTC)
                if retry_at > now:
                    waiting.add(sid)
            except (ValueError, KeyError, TypeError):
                continue
        return waiting

    def _provider_requeue_attempt(self, story_id: str) -> int:
        """Attempt count of the provider requeue that is the newest boundary
        in the status events, else 0; survives a restart."""
        with session_scope(self.engine) as db:
            rows = db.exec(
                select(StoryEvent.data)
                .where(StoryEvent.story_id == story_id, StoryEvent.kind == "status")
                .order_by(StoryEvent.id.desc())
            ).all()
        for raw in rows:
            try:
                data = json.loads(raw or "{}")
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            if data.get("from") == StoryStatus.QUEUED or data.get("from") == data.get("to"):
                continue
            attempt = data.get("attempt")
            if data.get("provider_requeue") is True and isinstance(attempt, int):
                return attempt
            return 0
        return 0

    def _status_flag_count(self, story_id: str, flag: str) -> int:
        with session_scope(self.engine) as db:
            rows = db.exec(
                select(StoryEvent.data).where(
                    StoryEvent.story_id == story_id, StoryEvent.kind == "status"
                )
            ).all()
        count = 0
        for raw in rows:
            try:
                data = json.loads(raw or "{}")
            except ValueError:
                continue
            if isinstance(data, dict) and data.get(flag) is True:
                count += 1
        return count

    def _requeue_pod_lost(
        self,
        story_id: str,
        cause: str,
        executor: pods.PodExecutor,
        *,
        what: str = "worker pod lost mid-run",
    ) -> bool:
        """Put a story whose worker pod was lost mid-run back in `queued`
        (a story in `ai_review` keeps its status), once (POD_LOST_REQUEUE_CAP).
        False, with nothing changed, when the story is no longer this run's (a
        cancel closes the pod, which raises the same PodRunLost) or the cap is
        used."""
        entry_statuses = (
            StoryStatus.IN_PROGRESS,
            StoryStatus.AI_REVIEW,
            StoryStatus.EXECUTING,
        )
        if not self._still_this_run(story_id, executor):
            return False
        attempt = self._pod_lost_requeues(story_id) + 1
        if attempt > POD_LOST_REQUEUE_CAP:
            return False
        note = redact_secrets(
            f"{what}: {cause}; requeued {attempt}/{POD_LOST_REQUEUE_CAP}"
        )
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None or story.status not in entry_statuses:
                return False
            prev = story.status
            if prev != StoryStatus.AI_REVIEW:
                story.status = StoryStatus.QUEUED
            story.error = None
            story.updated_at = utcnow()
            db.add(story)
            record_event(
                db,
                story_id,
                "status",
                {
                    "from": prev,
                    "to": story.status,
                    "note": note,
                    "pod_lost_requeue": True,
                    "attempt": attempt,
                },
            )
            db.add(StoryNote(story_id=story_id, body=note[:8192], author="fubala"))
            payload = story_payload(story)
        bus.publish("story", {"story": payload})
        log.info("story %s requeued after worker pod loss (%d)", story_id, attempt)
        return True

    # -- provider usage-limit holds -------------------------------------

    def _prune_provider_holds(self) -> None:
        """Drop expired holds; cheap enough to call from every tick."""
        now = utcnow()
        for pid, (until, _reason) in list(self._provider_holds.items()):
            if until <= now:
                del self._provider_holds[pid]

    def _load_provider_holds(self) -> None:
        try:
            stored = json.loads(get_provider_holds(self.engine) or "{}")
            for key, (until, reason) in stored.items():
                self._provider_holds[key] = (datetime.fromisoformat(until), reason)
            self._prune_provider_holds()
        except Exception:  # noqa: BLE001 - a hold is re-detected by the next run
            log.warning("loading the provider holds failed", exc_info=True)

    def _save_provider_holds(self) -> None:
        try:
            holds = {
                key: [until.isoformat(), reason]
                for key, (until, reason) in list(self._provider_holds.items())
            }
            set_provider_holds(self.engine, json.dumps(holds))
        except Exception:  # noqa: BLE001 - the hold still works in memory
            log.warning("storing the provider holds failed", exc_info=True)

    def _stop_if_held(self, story_id: str) -> None:
        """Recheck of a launched code run: when a hold gates it now, requeue
        the story and raise _LimitRequeued."""
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None:
                return
            hold = self._hold_for(story.model)
            queued = story.status == StoryStatus.QUEUED
        if hold is None:
            return
        if queued and story_id in self._silent_pickup:
            # the story never left queued: nothing to write
            self._silent_pickup.discard(story_id)
        else:
            self._requeue_for_rate_limit(story_id, hold[2], classification="rate_limit")
        raise _LimitRequeued()

    def _abort_merge(self, story_id: str, wt: Path) -> bool:
        """`workspaces.abort_merge` with its fallback and saved ref noted."""

        def note(data: dict[str, Any]) -> None:
            with session_scope(self.engine) as db:
                record_event(db, story_id, "note", {**data, "by": "fubala"})

        return workspaces.abort_merge(
            wt,
            on_fallback=lambda used, error: note(
                {"abort_merge_fallback": used, "error": redact_secrets(error)[:200]}
            ),
            on_saved=lambda ref: note({"saved_work_ref": ref}),
        )

    def _undo_branch_moves(
        self, story_id: str, wt: Path, moved: dict[str, str | None]
    ) -> None:
        """After a limit: abort a pending merge and take back the attempt's own
        branch moves. A branch or tree the coder changed is left alone."""
        try:
            self._abort_merge(story_id, wt)
            if (
                not moved
                or workspaces.worktree_head(wt) != moved["after"]
                or workspaces._git(wt, "status", "--porcelain").strip()
            ):
                return
            workspaces._git(wt, "reset", "-q", "--keep", str(moved["before"]))
        except workspaces.WorkspaceError as e:
            body = redact_secrets(f"the merge was not undone: {e}")[:8192]
            with session_scope(self.engine) as db:
                db.add(StoryNote(story_id=story_id, body=body, author="fubala"))
                record_event(db, story_id, "note", {"note": body, "feedback": False})
            return
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is not None and moved["old_base"]:
                story.base_ref = moved["old_base"]
                db.add(story)

    def _limit_hold_provider_ids(self, story_id: str, e: GatewayError) -> list[str]:
        """The provider ids a usage-limit hold for this error lands on, never
        an empty id: the error's model, else the story's model for its stage,
        else a leading `[id]` tag naming a known provider, else every
        claude_code provider."""
        provider_id = (e.model or "").split("/", 1)[0]
        if provider_id:
            return [provider_id]
        settings = load_settings(self.engine)
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is not None:
                provider_id = _stage_model_ref(story, settings).split("/", 1)[0]
                if provider_id:
                    return [provider_id]
            tag = re.match(r"\[([^\]]+)\]", str(e))
            if tag and db.get(Provider, tag.group(1)) is not None:
                return [tag.group(1)]
            return list(
                db.exec(select(Provider.id).where(Provider.kind == "claude_code")).all()
            )

    def _model_limit_ref(self, story_id: str, text: str, model: str | None) -> str:
        """The full model ref a one-model limit ("You've reached your Fable
        limit") holds: the error's model, else the story's model for its
        stage. Empty when the text is no one-model limit or no ref is known
        (the caller then holds the provider as before)."""
        if not headless_exec.MODEL_LIMIT_RE.search(text or ""):
            return ""
        if model and "/" in model:
            return model
        settings = load_settings(self.engine)
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            ref = _stage_model_ref(story, settings) if story is not None else ""
        return ref if "/" in ref else ""

    def _pickup_hold(
        self, story: Story, settings: dict, executors: dict[str, str]
    ) -> tuple[str, datetime, str] | None:
        """The hold gating this story's pickup, as `_hold_for` returns it.
        `story.status` is the status the pickup runs in. Every code-stage
        pickup is held by a provider hold, and so is a headless-executor
        story at every stage; a one-model hold gates every stage on it."""
        is_coder = _routes_to_coder(story, story.status)
        return self._hold_for(
            _stage_model_ref(story, settings),
            provider=is_coder
            or effective_execution(story, executors.get(story.project_id))
            == StoryExecution.HEADLESS,
        )

    def _hold_for(
        self, model_ref: str | None, *, provider: bool = True
    ) -> tuple[str, datetime, str] | None:
        """The active hold gating a run on `model_ref` as (key, until,
        reason): the provider hold (unless `provider` is False), else the
        hold on that one model. Keys are "<provider>" or "<provider>/<model>"."""
        if not model_ref or "/" not in model_ref:
            return None
        now = utcnow()
        keys = [model_ref.split("/", 1)[0]] if provider else []
        for key in [*keys, model_ref]:
            hold = self._provider_holds.get(key)
            if hold is not None and hold[0] > now:
                return key, hold[0], hold[1]
        return None

    def set_provider_hold(
        self, provider_id: str, reset_at: datetime | None, reason: str
    ) -> datetime:
        """Hold the provider until the stated usage-limit reset time. A full
        model ref ("<provider>/<model>") holds only that model.

        A stated reset is only trusted when plausible (in the future, at most
        24h out) and is capped at the provider's quota window; anything else
        falls back to PROVIDER_HOLD_FALLBACK_SECONDS. Returns the hold's
        expiry (UTC) — the caller reports it in the story note.
        """
        now = utcnow()
        until = now + timedelta(seconds=PROVIDER_HOLD_FALLBACK_SECONDS)
        if reset_at is not None and now < reset_at <= now + timedelta(hours=24):
            until = min(reset_at, now + timedelta(seconds=PROVIDER_HOLD_MAX_SECONDS))
        if not provider_id:
            # a hold under "" gates nothing: never store one
            log.warning("provider hold without a provider id dropped: %s", reason)
            return until
        self._provider_holds[provider_id] = (until, reason)
        self._save_provider_holds()
        return until

    def provider_holds(self) -> list[dict[str, Any]]:
        """Active holds, oldest first (GET /providers/limits). `model` names
        the held model of a one-model hold, None for a provider hold."""
        self._prune_provider_holds()
        return [
            {
                "provider_id": key.split("/", 1)[0],
                "model": key.split("/", 1)[1] if "/" in key else None,
                "until": until.isoformat(),
                "reason": reason,
            }
            for key, (until, reason) in sorted(
                self._provider_holds.items(), key=lambda kv: kv[1][0]
            )
        ]

    def clear_provider_hold(self, provider_id: str) -> bool:
        """Operator escape hatch: forget the hold so pickup resumes at the
        next tick. False when no hold was active. The provider's one-model
        holds go too. A legacy hold stored under "" gates nothing and cannot
        be addressed by the route, so any clear drops it too."""
        cleared = self._provider_holds.pop(provider_id, None) is not None
        for key in [k for k in self._provider_holds if k.startswith(f"{provider_id}/")]:
            del self._provider_holds[key]
            cleared = True
        legacy = self._provider_holds.pop("", None) is not None
        self._save_provider_holds()
        return cleared or legacy

    def _unrecognized_model_streak(self, story_id: str) -> int:
        # status events, not memory: the streak survives a restart
        with session_scope(self.engine) as db:
            rows = db.exec(
                select(StoryEvent.data)
                .where(StoryEvent.story_id == story_id, StoryEvent.kind == "status")
                .order_by(StoryEvent.id.desc())
            ).all()
        streak = 0
        for raw in rows:
            try:
                data = json.loads(raw or "{}")
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            facts = data.get("provider")
            if isinstance(facts, dict) and facts.get("unrecognized_model") is True:
                streak += 1
                continue
            if data.get("from") == StoryStatus.QUEUED or data.get("from") == data.get("to"):
                continue
            break
        return streak

    def _handle_unrecognized_model(
        self, story_id: str, story_model: str, reason: str, *, landing: bool = False
    ) -> bool:
        """A headless run ended with `[claude-code:unrecognized_model]`. For a
        model configured on a Claude Code provider that is a probable Max
        limit: short probe hold on the provider plus a requeue (True). A
        model not in the provider's list, or the fourth occurrence in a row,
        fails the story (False). With `landing` (a conflict round) nothing
        is requeued or failed: True records a landing status event carrying
        the fact, False leaves the park to the caller."""
        try:
            resolved = self.registry.resolve(story_model)
        except UnknownModelError:
            resolved = None
        if resolved is None or resolved.provider.kind != "claude_code":
            if not landing:
                self._fail(
                    story_id,
                    f"unrecognized model {story_model}: not in provider model list: {reason}",
                )
            return False
        provider_id = resolved.provider.id
        # a real limit hold is active: the story waits for the stated reset;
        # the exit neither counts toward the streak nor touches the hold
        self._prune_provider_holds()
        current = self._provider_holds.get(provider_id)
        if current is not None and not current[1].startswith(PROBE_HOLD_REASON_PREFIX):
            if landing:
                return True  # the round stays pending until the hold ends
            self._requeue_for_rate_limit(
                story_id,
                reason,
                reason=(
                    f"provider {provider_id} limited until "
                    f"{current[0].strftime('%Y-%m-%d %H:%M UTC')}"
                ),
                classification="rate_limit",
                facts={"model": story_model},
            )
            return True
        streak = self._unrecognized_model_streak(story_id)
        if streak >= 3:
            if not landing:
                self._fail(
                    story_id,
                    f"unrecognized_model 4 times in a row on {story_model} "
                    f"without a successful run: {reason}",
                )
            return False
        hold = unrecognized_model_hold_seconds()
        until = utcnow() + timedelta(seconds=hold)
        # a probe must never shorten a real limit hold
        self._prune_provider_holds()
        current = self._provider_holds.get(provider_id)
        if current is None or current[0] <= until:
            self.set_provider_hold(
                provider_id,
                until,
                f"{PROBE_HOLD_REASON_PREFIX}: {story_model}",
            )
        if landing:
            with session_scope(self.engine) as db:
                record_event(
                    db,
                    story_id,
                    "status",
                    {
                        "from": StoryStatus.LANDING,
                        "to": StoryStatus.LANDING,
                        "landing": True,
                        "note": "provider probable Max limit (unrecognized_model); "
                        "conflict round retries after the hold",
                        "provider": {"unrecognized_model": True, "model": story_model},
                    },
                )
            return True
        self._requeue_for_rate_limit(
            story_id,
            reason,
            reason=PROBE_HOLD_REASON_PREFIX,
            classification="rate_limit",
            facts={"unrecognized_model": True, "model": story_model},
        )
        return True

    def _requeue_for_rate_limit(
        self,
        story_id: str,
        error: str,
        reason: str = "rate limit",
        *,
        classification: str | None = None,
        facts: dict | None = None,
    ) -> None:
        """Provider rate limit or transient gateway error: don't fail the story
        — requeue with backoff (5 min doubling to 30 max) and let it finish when
        the window opens. Bounded: past `max_provider_retries` attempts the
        story fails with the last error, cascading to dependents like any
        permanent failure.

        A rate limit recorded as a hold that gates the story's next pickup is
        the whole wait: no own backoff, attempt count unchanged. A probe hold
        is a guess and keeps the backoff."""
        if classification is None:
            classification = (
                "rate_limit" if _is_rate_limit_error(error) else "server_error"
            )
        base = self._attempts.get(story_id)
        if base is None:
            base = self._provider_requeue_attempt(story_id)
        attempt = base + 1
        settings = load_settings(self.engine)
        max_retries = settings.get("max_provider_retries")
        try:
            max_retries = int(max_retries)
        except (TypeError, ValueError):
            max_retries = 5
        entry_statuses = (
            StoryStatus.IN_PROGRESS,
            StoryStatus.AI_REVIEW,
            StoryStatus.EXECUTING,
        )
        give_up = False
        hold_until: datetime | None = None
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            # the early-return guard runs before the cap-fail too: a story
            # that is no longer in flight is never requeued nor failed here
            if story is None or story.status not in entry_statuses:
                return
            # rate limits (provider quota windows can last hours) keep the
            # patient unbounded requeue; the cap binds transport/5xx only
            if attempt > max_retries and classification != "rate_limit":
                # give up: drop the backoff slot but KEEP the attempt counter
                # — _fail's cascade must not requeue this story if a late
                # transient error lands after the give-up (it would restart
                # the count and loop forever past the cap)
                self._backoff.pop(story_id, None)
                give_up = True
            else:
                prev = story.status
                if classification == "rate_limit":
                    # the same predicate as the tick, on the status the next
                    # pickup runs in: a hold that would not gate that pickup
                    # must keep the backoff, or the story relaunches every tick
                    project = (
                        db.get(Project, story.project_id) if story.project_id else None
                    )
                    story.status = (
                        StoryStatus.EXECUTING
                        if _routes_to_coder(story, StoryStatus.QUEUED)
                        else StoryStatus.IN_PROGRESS
                    )
                    hold = self._pickup_hold(
                        story,
                        settings,
                        {
                            story.project_id: (project.executor if project else None)
                            or StoryExecution.INTERNAL
                        },
                    )
                    if hold is not None and not hold[2].startswith(
                        PROBE_HOLD_REASON_PREFIX
                    ):
                        hold_until = hold[1]
                if hold_until is None:
                    self._attempts[story_id] = attempt
                    delay = min(300 * 2 ** (attempt - 1), 1800)
                    self._backoff[story_id] = (time.monotonic() + delay, attempt)
                    wait = {
                        "note": f"provider {reason}; retry in ~{delay // 60} min "
                        f"(attempt {attempt})",
                        "attempt": attempt,
                        "provider_requeue": True,
                        "retry_at": (utcnow() + timedelta(seconds=delay)).isoformat(),
                    }
                else:
                    # no retry_at: a hold-wait never blocks after a restart
                    wait = {
                        "note": f"provider {reason}; waits for hold until "
                        f"{hold_until.strftime('%Y-%m-%d %H:%M UTC')}",
                        "attempt": base,
                        "provider_requeue": True,
                        "hold_wait": True,
                        "hold_until": hold_until.isoformat(),
                    }
                story.status = StoryStatus.QUEUED
                story.error = None
                story.updated_at = utcnow()
                db.add(story)
                record_event(
                    db,
                    story_id,
                    "status",
                    {
                        "from": prev,
                        "to": StoryStatus.QUEUED,
                        **wait,
                        **({"provider": facts} if facts else {}),
                    },
                )
                payload = story_payload(story)
        if give_up:
            self._fail(story_id, error, facts=facts)
            return
        bus.publish("story", {"story": payload})
        if hold_until is not None:
            log.info(
                "story %s %s; waits for hold until %s",
                story_id,
                reason,
                hold_until.strftime("%Y-%m-%d %H:%M UTC"),
            )
            return
        log.info(
            "story %s %s; backoff %ss (attempt %s)", story_id, reason, delay, attempt
        )

    def _fail(
        self,
        story_id: str,
        error: str,
        *,
        facts: dict | None = None,
        fail_kind: str | None = None,
    ) -> None:
        """Failure can strike in any stage, so accept any in-flight status."""
        self._devnode_wait_drop(story_id)
        final = self._finish(
            story_id,
            StoryStatus.FAILED,
            (
                StoryStatus.IN_PROGRESS,
                StoryStatus.AI_REVIEW,
                StoryStatus.EXECUTING,
            ),
            error=error,
            provider=facts,
            fail_kind=fail_kind,
        )
        if final != StoryStatus.FAILED:
            return
        self._cascade_failure(
            story_id, error, kind="cancelled" if error.startswith("cancelled by ") else "failed"
        )

    def _fail_deliberate(
        self,
        story_id: str,
        phase: str,
        executor: str,
        fail: DeliberateFail,
        tokens: int,
    ) -> None:
        """A session ended the run on purpose: failed, marked "deliberate",
        with the reason, what is missing and what would unblock it recorded
        as the error, a note and an event. Never touches `_attempts` or
        `_backoff`: a deliberate fail is not retried automatically."""
        error = fail.summary()
        wait_ignored = fail.wait_ignored
        if phase == "spec" and fail.wait is not None:
            parked, wait_ignored = self._park_deliberate(story_id, fail)
            if parked:
                return
        final = self._finish(
            story_id,
            StoryStatus.FAILED,
            (
                StoryStatus.IN_PROGRESS,
                StoryStatus.AI_REVIEW,
                StoryStatus.EXECUTING,
            ),
            error=error,
            fail_kind="deliberate",
            fail_tokens=tokens,
        )
        if final is None:
            return  # the run was cancelled or taken over meanwhile
        with session_scope(self.engine) as db:
            db.add(StoryNote(story_id=story_id, body=error, author="fubala"))
            if wait_ignored:
                db.add(
                    StoryNote(
                        story_id=story_id,
                        body=f"FUBALA_WAIT ignored: {wait_ignored}",
                        author="fubala",
                    )
                )
            record_event(
                db,
                story_id,
                "note",
                {
                    "deliberate_fail": True,
                    "phase": phase,
                    "executor": executor,
                    "reason": fail.reason,
                    "missing": fail.missing,
                    "unblock": fail.unblock,
                    "tokens": tokens,
                    "feedback": False,
                },
            )
        bus.publish(
            "story_log",
            {"story_id": story_id, "text": f"[{phase}] deliberate fail: {fail.reason}\n"},
        )
        if final == StoryStatus.FAILED:
            self._cascade_failure(story_id, error)

    def _park_deliberate(
        self, story_id: str, fail: DeliberateFail
    ) -> tuple[bool, str | None]:
        """A spec fail that proposes a wait (`fail.wait`, within the allowed
        horizon) parks the story instead of failing it. (False, why) means:
        fail as usual and note why the wait was ignored."""
        assert fail.wait is not None
        until, reason = fail.wait
        if until <= utcnow():
            return False, "date not in the future"
        if until > utcnow() + timedelta(days=WAIT_MAX_DAYS):
            return False, f"date more than {WAIT_MAX_DAYS} days away"
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None or story.status not in (
                StoryStatus.IN_PROGRESS,
                StoryStatus.AI_REVIEW,
                StoryStatus.EXECUTING,
            ):
                return False, None
            try:
                payload = wait_queue.park(
                    db, story, until, reason, StoryStatus.QUEUED, "fubala"
                )
            except ValueError as e:
                return False, str(e)
            db.add(
                StoryNote(
                    story_id=story_id,
                    body=f"parked until {as_utc_iso(until)}: {reason} ({fail.summary()})",
                    author="fubala",
                )
            )
        self._devnode_wait_drop(story_id)
        bus.publish("story", {"story": payload})
        wait_queue.block_dependents(self.engine, story_id)
        return True, None

    def _fail_infrastructure(
        self,
        story_id: str,
        error: str,
        *,
        facts: dict | None = None,
        note_extra: dict | None = None,
    ) -> None:
        """A provider/credential failure (missing key, auth rejected, dead
        endpoint): fail with the "infrastructure: " prefix and tag the run
        with an infra-marked note event carrying the model.

        story.model is KEPT: an operator retry at stage=queued re-runs on the
        same model (the scheduler only replaces it when the registry says it
        is unusable, and then never with a cheaper skill tier). Clearing it
        here used to make every retry silently downgrade to whatever was
        cheapest. The spec itself is untouched; dependencies cascade like any
        other failure."""
        self._devnode_wait_drop(story_id)
        model: str | None = None
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None:
                return
            model = story.model
        prefixed = f"infrastructure: {error}"
        final = self._finish(
            story_id,
            StoryStatus.FAILED,
            (
                StoryStatus.IN_PROGRESS,
                StoryStatus.AI_REVIEW,
                StoryStatus.EXECUTING,
            ),
            error=prefixed,
            provider=facts,
        )
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is not None:
                record_event(
                    db,
                    story_id,
                    "note",
                    {
                        "infra": True,
                        "model": model,
                        "error": error,
                        **({"provider": facts} if facts else {}),
                        **(note_extra or {}),
                    },
                )
                payload = story_payload(story)
                bus.publish("story", {"story": payload})
        if final == StoryStatus.FAILED:
            self._cascade_failure(story_id, prefixed)
        log.warning(
            "story %s failed on infrastructure error (model %s): %s",
            story_id,
            model,
            error,
        )

    def _cascade_failure(self, story_id: str, error: str, kind: str = "failed") -> None:
        cascade_failure(self.engine, story_id, kind=kind)

    async def _generate_spec(self, story_id: str) -> None:
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None or not (
                story.status == StoryStatus.IN_PROGRESS
                or (story.status == StoryStatus.QUEUED and story_id in self._silent_pickup)
            ):
                return
            if review_freeze.is_frozen(db, story):
                return
            project_id = story.project_id
        # no session across the sync below: a parked story must not hold a
        # pool connection (12 Nov incident: two per story, pool exhausted)
        settings = load_settings(self.engine)
        proj_root, _, proj_id = self._project_roots(project_id)
        spec_root = proj_root or settings.get("project_root")
        # push delivery: the spec writer reads this root, so it must be
        # current with the remote default branch first
        await self._sync_push_root_async(proj_id, story_id, spec_root)
        # a story with a target branch is specced on that branch's head, in a
        # fresh detached checkout (never the root, which sits on the default
        # branch); rebuilt on every run so a retry sees the new head
        checkout = None
        target = None
        try:
            target, target_delivery, target_repo = self._story_target(story_id)
            if target and spec_root:
                from .forge import project_push_env

                with Session(self.engine) as db:
                    project = db.get(Project, project_id)
                    sync_env = project_push_env(project) if project else None
                await asyncio.to_thread(
                    workspaces.ensure_target_branch,
                    spec_root,
                    target,
                    delivery=target_delivery,
                    repo_row=target_repo,
                )
                sha = await asyncio.to_thread(
                    workspaces.resolve_target_tip,
                    spec_root,
                    target,
                    delivery=target_delivery,
                    repo_row=target_repo,
                    extra_env=sync_env if target_delivery == ProjectDelivery.PUSH else None,
                )
                checkout = await asyncio.to_thread(
                    workspaces.create_spec_worktree, spec_root, story_id, sha
                )
                checkout_line = (
                    f"You are reading `{target}` at `{sha[:12]}`. "
                    "Treat it as main."
                )
            elif spec_root:
                try:
                    label = await asyncio.to_thread(workspaces.root_branch_label, spec_root)
                    checkout_line = f"You are reading `{label}`."
                except workspaces.WorkspaceError:
                    checkout_line = ""  # not a git root: nothing to name
            else:
                checkout_line = ""
        except workspaces.WorkspaceError as exc:
            if checkout is not None:
                await asyncio.to_thread(self._remove_spec_checkout, spec_root, story_id)
            self._fail(story_id, f"target branch {target}: {exc}" if target else str(exc))
            return
        context_root = spec_root
        if checkout is not None:
            spec_root = str(checkout)
        try:
            await self._generate_spec_body(
                story_id, settings, proj_id, spec_root, context_root, checkout_line
            )
        finally:
            if checkout is not None:
                await asyncio.to_thread(self._remove_spec_checkout, context_root, story_id)

    @staticmethod
    def _remove_spec_checkout(root, story_id: str) -> None:
        try:
            workspaces.remove_spec_worktree(root, story_id)
        except Exception as exc:  # best effort: the next run clears leftovers
            log.debug("spec checkout removal failed for %s: %s", story_id, exc)

    # ---- memory facts in the stage prompts ---------------------------------

    async def _memory_call(self, story_id: str, role: str, fn: Callable, *args):
        """`fn(story_id, role, *args)` in a thread under the cap. The memory
        never fails a story: any problem is one log line and None."""
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(fn, story_id, role, *args), MEMORY_PROMPT_CAP_S
            )
        except TimeoutError:
            reason = "timeout"
        except Exception as e:  # noqa: BLE001
            reason = type(e).__name__  # SQL error messages carry story text
        log.warning("story %s: memory for %s failed: %s", story_id, role, reason)
        return None

    async def _memory_block(self, story_id: str, role: str) -> tuple[str, list[str]]:
        """(prompt block, ids in it); ("", []) leaves the prompt as it was."""
        story = self._memory_story(story_id, role)
        if story is None:
            return "", []
        built = await self._memory_call(story_id, role, self._memory_block_sync, story)
        return built or ("", [])

    def _memory_story(self, story_id: str, role: str) -> Story | None:
        """The story, when it gets memory; else one log line says why not.
        Runs on the loop: with the memory off a stage must not yield here, or it
        could lose its place for a model slot to a less urgent story."""
        try:
            with Session(self.engine) as db:
                story = db.get(Story, story_id)
                project = db.get(Project, story.project_id) if story and story.project_id else None
                on = bool(project and project.memory_in_prompts)
        except Exception as e:  # noqa: BLE001
            log.warning(
                "story %s: memory for %s failed: %s", story_id, role, type(e).__name__
            )
            return None
        if on and self.engine.dialect.name == "postgresql":
            return story
        log.info(
            "story %s: no memory for %s: %s", story_id, role, "sqlite" if on else "off"
        )
        return None

    def _memory_block_sync(
        self, story_id: str, role: str, story: Story
    ) -> tuple[str, list[str]]:
        cited = [] if role == "spec_writer" else parse_memory_lines(story.spec)[0]
        with memory.transaction(self.engine) as conn:
            block, ids, omitted = memory_pack.prompt_block(
                conn,
                role=role,
                project_id=story.project_id,
                epic_id=story.epic_id,
                story_text=f"{story.title} {story.description} {story.acceptance}",
                cited=set(cited),
            )
        if not block:
            log.info("story %s: no memory for %s: empty", story_id, role)
        if omitted:
            log.warning(
                "story %s: owner rules left out of the %s memory: %s",
                story_id, role, ", ".join(omitted),
            )
        return block, ids

    async def _memory_given(self, story_id: str, role: str, ids: list[str]) -> None:
        if ids:
            await self._memory_call(story_id, role, self._memory_given_sync, ids)

    def _memory_given_sync(self, story_id: str, role: str, ids: list[str]) -> None:
        with memory.transaction(self.engine) as conn:
            for fact_id in ids:
                memory.record_use(conn, "given", fact_id, story_id, role)

    async def _memory_cited(self, story_id: str, role: str, text: str | None) -> None:
        """Record what a stage's own output cites and calls wrong."""
        cited, wrong = parse_memory_lines(text)
        if not (cited or wrong):
            return
        story = self._memory_story(story_id, role)
        if story is not None:
            await self._memory_call(
                story_id, role, self._memory_cited_sync, story, cited, wrong
            )

    def _memory_cited_sync(
        self,
        story_id: str,
        role: str,
        story: Story,
        cited: list[str],
        wrong: dict[str, str],
    ) -> None:
        with memory.transaction(self.engine) as conn:
            facts = memory.facts_in_scope(
                conn, [*cited, *wrong], story.project_id, story.epic_id
            )
            for fact_id in cited:
                if fact_id in facts:
                    memory.record_use(conn, "cited", fact_id, story_id, role)
            for fact_id, why in wrong.items():
                fact = facts.get(fact_id)
                if fact is None or not memory.record_use(conn, "wrong", fact_id, story_id, role):
                    continue
                why = redact_secrets(why) or "no reason given"
                if fact["kind"] == "owner_rule":
                    # only a human or coordinator changes a rule: tell them
                    with Session(bind=conn) as db:
                        record_event(
                            db,
                            story_id,
                            "note",
                            {
                                "reason": f"{role} says owner rule {fact_id} is wrong: {why}",
                                "by": "fubala",
                                "feedback": False,
                            },
                        )
                        db.commit()
                elif fact["state"] == "current":
                    memory.mark_wrong(conn, fact, why, role)

    async def _generate_spec_body(
        self, story_id, settings, proj_id, spec_root, context_root, checkout_line
    ) -> None:
        spec_writer_prompt = effective_prompt(self.engine, "spec_writer_prompt")
        memory_block, memory_ids = await self._memory_block(story_id, "spec_writer")
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None:
                return
            feedback = self._reject_feedback(db, story_id)
            context = context_files_block(settings, [context_root])
            # project brief opt-in: ONLY Owner rules + Non-goals + the epic
            # description; "" (prompt byte-identical) when the flag is off
            brief_block, brief_version = spec_prompt_block(db, proj_id, story.epic_id)
            # project scope: independent of the brief opt-in, "" without one
            scope_block = scope_prompt_block(db, proj_id)
            tier_block = _tier_claim_block(
                story, db.get(Epic, story.epic_id) if story.epic_id else None
            )
            epic_scope_block = epic_scope_prompt_block(db, story.epic_id)
            system_prompt = "\n\n".join(
                p
                for p in (
                    # a stored per-app override may predate the fail-fast rules
                    with_fail_rules(spec_writer_prompt),
                    context,
                    brief_block,
                    scope_block,
                    epic_scope_block,
                    memory_block,
                    tier_block,
                    _BUDGET_PROPOSAL_BLOCK,
                )
                if p
            )
            prompt_args = (
                story,
                [f"{item.reason} (from {label})" for item, label in _labels(feedback)],
            )
            user_prompt = _build_user_prompt(*prompt_args, last_spec=story.spec)
            block_prompt = _build_user_prompt(
                *prompt_args, last_spec=story.spec, children_block=True
            )
            if checkout_line:
                user_prompt += "\n\n## Checkout\n" + checkout_line
                block_prompt += "\n\n## Checkout\n" + checkout_line
            # read at pickup so the statuses are current; "" without deps
            deps_block = _dependencies_block(db, story)
            if deps_block:
                user_prompt += "\n\n" + deps_block
                block_prompt += "\n\n" + deps_block
            story_model = story.model
            # captured while the session is open: the instance is detached
            # by the time the (long) agent call below returns
            story_kind = story.kind or StoryKind.CODE
            ref_list = json.loads(story.refs or "[]")

        # the spec phase has its own model setting; empty = the story's model
        model, phase_error = self._phase_model(settings, "spec_model", story_model)
        if phase_error is not None or model is None:
            self._fail(story_id, phase_error or "spec_model: no model")
            return
        bus.publish(
            "story_log", {"story_id": story_id, "text": f"[spec] using model {model}\n"}
        )

        await self._memory_given(story_id, "spec_writer", memory_ids)

        # the spec writer is a grounded agent: it may inspect the STORY'S
        # project and the board (read-only tools) before writing the spec —
        # never the global project root, which is a different repo
        settings = load_settings(self.engine)
        policy = ToolPolicy.from_settings(settings)
        refs_block = await self._stage_refs(story_id, ref_list)
        if refs_block:
            user_prompt += "\n\n" + refs_block
            block_prompt += "\n\n" + refs_block
        if self._resumed_this_stage(story_id):
            user_prompt += "\n\n" + _resumed_section(None, None, False)
            block_prompt += "\n\n" + _resumed_section(None, None, False)
        cli_target = self._claude_code_target(model)
        # no model has a create_story tool: every spec emits a children block
        user_prompt = block_prompt
        spec_messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        spec_effort = self._cli_effort(model, settings.get("spec_effort"))
        self._defer_phase(story_id, "spec", model, spec_effort)
        # one model slot per spec call; a pod spec session builds its pod
        # (and graph) only inside it
        ungated = (
            cli_target is None
            or not spec_root
            or str(settings.get("run_executor") or "") != "pod"
        )
        if ungated:
            if not self._commit_pickup(story_id):
                return  # no model call may run silently
            self._flush_phase(story_id)
        async with self._model_slot(story_id):
            if ungated:
                self._clear_start_clock(story_id)
            if cli_target is not None:
                # Claude Max: the spec writer is one Claude Code session in the
                # project root with read-only built-ins (Read, Grep, Glob), not
                # Fubala's tool loop (the OAuth token only works via the CLI)
                result = await self._run_spec_cli(
                    story_id, cli_target, spec_messages, spec_root, settings, policy,
                    spec_effort, tools_on=policy.spec_tools_enabled,
                )
            else:
                result, _ = await self._one_shot_turn(
                    story_id, model, spec_messages, settings,
                    timeout=policy.timeout_seconds,
                    max_output_tokens=_phase_budget(settings, "spec_max_output_tokens"),
                    effort=spec_effort,
                )

        # Deliverable guard: a thinking-only phase must not pass stale tool-
        # round narration off as the spec. Incomplete runs and texts missing
        # the mandatory sections get ONE corrective nudge; still bad → the
        # story fails and never reaches AI review.
        spec_text = result.text
        spec_fail = parse_fail(spec_text)
        if spec_fail is not None:
            # the writer ended the run on purpose: no nudge, no children
            tokens = result.tokens or (
                (result.usage.prompt_tokens + result.usage.completion_tokens)
                if result.usage is not None
                else 0
            )
            self._fail_deliberate(
                story_id, "spec", StoryExecution.INTERNAL, spec_fail, tokens
            )
            return
        if result.complete and _deliverable_ok(spec_text, story_kind):
            spec_text = self._create_block_children(story_id, story_kind, spec_text)
            spec_text = self._with_child_section(story_id, story_kind, spec_text)
            spec_text = _stamp_brief_version(spec_text, brief_version)
            target, spec_text = self._apply_tier_assessment(story_id, spec_text)
            spec_text = self._apply_budget_proposal(story_id, spec_text)
            await self._memory_cited(story_id, "spec_writer", spec_text)
            self._finish(
                story_id,
                target,
                StoryStatus.IN_PROGRESS,
                spec=spec_text,
                verify_result=(
                    # info/prep stories have no verify stage — stamping n/a here
                    # is atomic with the AI_REVIEW transition, so the outcome
                    # panel never shows a phantom "verify failed" for a story
                    # that was never meant to run code. `applicable: false` (no
                    # `passed` key) is checked BEFORE any !passed logic.
                    json.dumps({"applicable": False})
                    if story_kind != StoryKind.CODE
                    else None
                ),
            )
            return

        corrective = (
            "[system] Your previous output was not a usable spec: it was "
            "empty, truncated by the output limit, or missing mandatory "
            "sections. Write the full spec now, with sections "
            + ", ".join(REQUIRED_SPEC_SECTIONS)
            + " as markdown headings. Do not narrate; emit the spec itself."
        )
        bus.publish(
            "story_log",
            {"story_id": story_id, "text": "[spec] incomplete spec; nudging once\n"},
        )
        self._record_phase(story_id, "spec_nudge", model, spec_effort)
        nudge_messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
            {"role": "assistant", "content": spec_text or "(no output)"},
            {"role": "user", "content": corrective},
        ]
        async with self._model_slot(story_id):
            if cli_target is not None:
                # the nudge runs in the same CLI session path as the main spec
                text, usage = await self._spec_cli_session(
                    story_id, cli_target, nudge_messages, spec_root, settings,
                    cli_tools="", max_turns=None,
                    timeout=float(policy.timeout_seconds or 600),
                    effort=spec_effort, spec_tag=f"{story_id}-spec",
                )
                second = AgentResult(
                    text=text,
                    usage=usage,
                    rounds=1,
                    tool_calls=0,
                    complete=(usage.finish_reason or "") != "length",
                )
            else:
                second, _ = await self._one_shot_turn(
                    story_id, model, nudge_messages, settings,
                    timeout=policy.timeout_seconds,
                    max_output_tokens=_phase_budget(settings, "spec_max_output_tokens"),
                    effort=spec_effort,
                )
        if second.complete and _deliverable_ok(second.text, story_kind):
            target, spec_text = self._apply_tier_assessment(
                story_id,
                _stamp_brief_version(
                    self._with_child_section(
                        story_id,
                        story_kind,
                        self._create_block_children(story_id, story_kind, second.text),
                    ),
                    brief_version,
                ),
            )
            spec_text = self._apply_budget_proposal(story_id, spec_text)
            await self._memory_cited(story_id, "spec_writer", spec_text)
            self._finish(
                story_id,
                target,
                StoryStatus.IN_PROGRESS,
                spec=spec_text,
                verify_result=(
                    json.dumps({"applicable": False})
                    if story_kind != StoryKind.CODE
                    else None
                ),
            )
            return

        bus.publish(
            "story_log",
            {
                "story_id": story_id,
                "text": "[spec] no usable spec after corrective nudge; failing\n",
            },
        )
        self._fail(story_id, "spec phase produced no spec")

    def _apply_budget_proposal(self, story_id: str, text: str) -> str:
        """Store the spec writer's budget proposal (or clear a stale one) and
        return the spec without the FUBALA_BUDGET line. A rejected line is a
        note, never a failure."""
        value, reason, stripped = _parse_budget_line(text)
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None:
                return stripped
            story.proposed_max_tool_calls = value
            story.proposed_max_tool_calls_reason = reason if value is not None else None
            db.add(story)
            if value is None and reason:
                record_event(
                    db,
                    story_id,
                    "note",
                    {
                        "reason": f"budget proposal ignored (needs {_BUDGET_MIN}..{_BUDGET_MAX} "
                        f"and a reason): {reason}",
                        "by": "fubala",
                    },
                )
        return stripped

    def _apply_tier_assessment(self, story_id: str, text: str) -> tuple[str, str]:
        """Check the spec writer's tier line against the claim. Returns the
        target status and the spec text without the line. Only ever raises a
        tier; a lower assessment is a note."""
        parsed = _parse_tier_line(text)
        stripped = parsed.stripped if parsed else _TIER_LINE_RE.sub("", text)
        target = StoryStatus.AI_REVIEW
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None:
                return target, stripped
            if parsed is None:
                record_event(
                    db,
                    story_id,
                    "note",
                    {
                        "reason": "tier assessment missing or malformed; tier unchanged",
                        "by": "fubala",
                    },
                )
                return target, stripped
            assessed, outside, owner_rule, reason = parsed[:4]
            old = story.tier or 1
            if assessed < old:
                record_event(
                    db,
                    story_id,
                    "note",
                    {
                        "reason": f"spec assessed tier {assessed} (claimed {old}): {reason}; "
                        "tier unchanged",
                        "by": "fubala",
                    },
                )
            elif assessed > old:
                missing = None
                if not outside.lower().startswith(_TIER_SCOPE_SOURCES):
                    missing = "no `outside:` naming the project scope, epic scope or brief"
                elif _cites_owner_rule(story.tier_reason) and not owner_rule:
                    missing = "no `owner_rule:` rebuttal of the filer's owner rule"
                if missing:
                    record_event(
                        db,
                        story_id,
                        "note",
                        {
                            "reason": f"spec raise to tier {assessed} not applied: {missing}; "
                            f"model reason: {reason}; tier unchanged",
                            "by": "fubala",
                        },
                    )
                    return target, stripped
                project = db.get(Project, story.project_id) if story.project_id else None
                coordinator = ((project.coordinator if project else None) or "").strip()
                new = effective_tier(assessed, coordinator)
                trace = f"outside: {outside}"
                if owner_rule:
                    trace += f"; owner rule: {owner_rule}"
                story.tier = new
                story.tier_reason = (
                    f"{reason} ({trace}); filed as tier {old}: {story.tier_reason or 'not stated'}"
                )
                story.tier_decided_by = None
                story.updated_at = utcnow()
                db.add(story)
                record_event(
                    db,
                    story_id,
                    "tier",
                    with_actor_role({"from": old, "to": new, "reason": reason}, None),
                )
                if new == 3:
                    target = StoryStatus.PROPOSED
        return target, stripped

    def _create_block_children(self, story_id: str, kind: str, text: str) -> str:
        """Prep spec run through the CLI: create the children named in the
        `fubala-children` block via create_child (project, epic and depends_on are
        forced there), skip titles that already exist, return the text without
        the block (plus a `## Child block errors` section when needed)."""
        if kind != StoryKind.PREP:
            return text
        entries, errors, stripped = prep_children.parse_children_block(text)

        def norm(title: str) -> str:
            return " ".join((title or "").lower().split())

        with session_scope(self.engine) as db:
            seen = {
                norm(c.title): c.id
                for c in db.exec(select(Story)).all()
                if story_id in json.loads(c.depends_on or "[]")
            }
        results: list[str] = []
        by_title: dict[str, str] = {}
        by_pos: dict[int, str] = {}

        def resolve(dep: str) -> str:
            with session_scope(self.engine) as db:
                if db.get(Story, dep) is not None:
                    return dep
            key = dep.strip()
            if key in by_title:
                return by_title[key]
            if key.startswith("#") and key[1:].isdigit() and int(key[1:]) in by_pos:
                return by_pos[int(key[1:])]
            return dep

        for pos, entry in entries:
            title = str(entry.get("title") or "")
            if norm(title) in seen:
                results.append(f"skipped existing child: {title}")
                by_title[title.strip()] = by_pos[pos] = seen[norm(title)]
                continue
            deps = [resolve(str(d)) for d in entry.get("depends_on") or []]
            if story_id not in deps:
                deps.append(story_id)
            new_id, error = prep_children.create_child(
                self.engine, story_id, {**entry, "depends_on": deps}
            )
            if error is not None:
                results.append(json.dumps({"error": error}))
                errors.append(f"{title or '(untitled)'}: {error}")
            elif new_id is not None:
                results.append(
                    f"created story {new_id} '{title.strip()[:200]}' in backlog — a human "
                    "queues it when ready"
                )
                seen[norm(title)] = new_id
                by_title[title.strip()] = by_pos[pos] = new_id
        lines = [f"[spec] children: {line}" for line in results + errors]
        if lines:
            bus.publish("story_log", {"story_id": story_id, "text": "\n".join(lines) + "\n"})
            with session_scope(self.engine) as db:
                record_event(
                    db, story_id, "note",
                    {"phase": "spec", "children": results, "child_errors": errors},
                )
        if errors:
            stripped = (
                stripped.rstrip() + "\n\n## Child block errors\n"
                + "\n".join(f"- {e}" for e in errors) + "\n"
            )
        return stripped

    def _with_child_section(self, story_id: str, kind: str, text: str) -> str:
        """Prep runs: append (or replace) a deterministic `## Child stories`
        section listing every story whose depends_on contains this id."""
        if kind != StoryKind.PREP:
            return text
        with session_scope(self.engine) as db:
            children = [
                (c.id, c.title)
                for c in db.exec(select(Story)).all()
                if story_id in json.loads(c.depends_on or "[]")
            ]
        body = text.rstrip()
        match = re.search(r"^## Child stories[ \t]*$", body, flags=re.MULTILINE)
        if match:
            rest = re.search(r"^## ", body[match.end():], flags=re.MULTILINE)
            tail = body[match.end() + rest.start():] if rest else ""
            body = body[: match.start()].rstrip() + ("\n\n" + tail.strip() if tail else "")
        if not children:
            return body
        lines = [f"- {cid}: {title}" for cid, title in children]
        return body + "\n\n## Child stories\n" + "\n".join(lines) + "\n"

    def _claude_code_target(self, model: str | None):
        """(resolved model, key) when `model` belongs to a CLI provider (a
        claude_code Max provider, or an Anthropic-compatible base_url provider
        such as the z.ai plan), else None: those providers cannot run
        Fubala's tool loop and use the CLI instead."""
        try:
            resolved = self.registry.resolve(model or "")
        except UnknownModelError:
            return None
        if not is_cli_provider(resolved.provider):
            return None
        return resolved, self.registry.effective_key(resolved.provider)

    def _phase_model(
        self, settings: dict, key: str, story_model: str | None
    ) -> tuple[str | None, str | None]:
        """(model, error) for a phase with its own model setting (`spec_model`,
        `review_model`). An empty setting means the story's model. A set one
        must be usable right now; otherwise the error names the setting, the
        model and the reason, and the caller fails the story. Never a silent
        fallback to another model."""
        wanted = (settings.get(key) or "").strip()
        if not wanted:
            return story_model, None
        _, reason = self.registry.resolve_usable(wanted)
        if reason is not None:
            return None, f"{key} {wanted} is not usable: {reason}"
        return wanted, None

    def _cli_effort(self, model: str | None, effort: str | None) -> str | None:
        """The --effort value to hand a phase, or None: empty settings and
        every non-claude_code model send nothing (their argv and gateway calls
        stay untouched)."""
        effort = (effort or "").strip()
        if not effort:
            return None
        target = self._claude_code_target(model)
        if target is None or target[0].provider.kind != "claude_code":
            return None
        return effort

    def _defer_phase(
        self, story_id: str, phase: str, model: str | None, effort: str | None
    ) -> None:
        self._pending_phase.setdefault(story_id, []).append((phase, model, effort))

    def _flush_phase(self, story_id: str) -> None:
        for entry in self._pending_phase.pop(story_id, []):
            self._record_phase(story_id, *entry)

    def _drop_phase(self, story_id: str) -> None:
        self._pending_phase.pop(story_id, None)

    def _record_phase(
        self, story_id: str, phase: str, model: str | None, effort: str | None
    ) -> None:
        """One note per phase run naming the model and the effort sent."""
        with session_scope(self.engine) as db:
            record_event(
                db,
                story_id,
                "note",
                {"phase": phase, "model": model, "effort": effort},
            )

    async def _run_spec_cli(
        self, story_id, target, messages, spec_root, settings, policy, effort=None,
        tools_on=True,
    ) -> AgentResult:
        spec_tag = f"{story_id}-spec"
        if spec_root and str(settings.get("run_executor") or "") == "pod":
            # the session runs in a worker pod placed like the coder's, built
            # lazily here so specs that are no CLI session never get a pod
            if story_id not in self._executors:
                executor = self._make_executor(story_id, asyncio.get_running_loop())
                if executor is not None:
                    self._executors[story_id] = executor
            if not await self._fallback_gate(story_id):
                raise _HeadlessRequeued()  # requeued: the dev node is full
            self._gated.add(story_id)  # a review in this run reuses the pod
        try:
            text, usage = await self._spec_cli_session(
                story_id, target, messages, spec_root, settings,
                cli_tools=READ_ONLY_CLI_TOOLS if tools_on else "",
                max_turns=(policy.max_tool_calls or 40) + 1 if tools_on else None,
                timeout=float(policy.timeout_seconds or 600),
                effort=effort,
                spec_tag=spec_tag,
            )
        finally:
            code_graph.cleanup(spec_tag)
        bus.publish("story_log", {"story_id": story_id, "text": text})
        return AgentResult(
            text=text,
            usage=usage,
            rounds=1,
            tool_calls=0,
            complete=(usage.finish_reason or "") != "length",
        )

    def _spec_pod(self, story_id: str, spec_root) -> pods.PodExecutor | None:
        """The run's executor when a spec CLI session may run in its pod."""
        executor = self._executors.get(story_id)
        if executor is not None and executor.mode == "pod" and not executor.disabled and spec_root:
            return executor
        return None

    async def _spec_cli_session(
        self, story_id, target, messages, spec_root, settings, *,
        cli_tools, max_turns, timeout, effort, spec_tag,
    ) -> tuple[str, Any]:
        """One spec-phase `claude -p` session: in the run's worker pod when
        there is one, else (no pod, or PodUnavailable before the exec started)
        as a local child process; in pod mode the story waits instead.
        PodRunLost after it started is never rerun locally: the first loss
        requeues the story, a second fails it."""
        ceiling = int(settings.get("spec_token_ceiling") or 0)
        try:
            return await self._spec_cli_run(
                story_id, target, messages, spec_root, settings, ceiling,
                cli_tools=cli_tools, max_turns=max_turns, timeout=timeout,
                effort=effort, spec_tag=spec_tag,
            )
        except headless_exec.TokenCeilingHit as hit:
            self._fail_deliberate(
                story_id, "spec", StoryExecution.INTERNAL,
                DeliberateFail(
                    reason=f"token ceiling {ceiling} reached before a deliverable",
                    missing="(unknown)",
                    unblock="split the story or raise the ceiling",
                ),
                hit.tokens,
            )
            raise _DeliberateFailStop() from None

    async def _spec_cli_run(
        self, story_id, target, messages, spec_root, settings, ceiling, *,
        cli_tools, max_turns, timeout, effort, spec_tag,
    ) -> tuple[str, Any]:
        from .providers import claude_code as cc

        resolved, key = target
        max_output_tokens = _phase_budget(settings, "spec_max_output_tokens")
        output_setting = (
            "spec_max_output_tokens"
            if int(settings.get("spec_max_output_tokens") or 0)
            else "FUBALA_MAX_OUTPUT_TOKENS"
        )
        pod_ex = self._spec_pod(story_id, spec_root)
        pod_only = str(settings.get("run_executor") or "") == "pod"
        if pod_only and pod_ex is None:
            if not spec_root:  # waiting cannot fix this
                self._fail_infrastructure(
                    story_id, "run_executor=pod needs a project root for the spec session"
                )
                raise _HeadlessAborted()
            self._wait_for_pod(story_id)
            raise _HeadlessRequeued()
        refs_dir = self._refs_dir(story_id)
        if pod_ex is not None:
            graph_on = bool(cli_tools) and self._code_graph_project(story_id)[1]
            pod_ex.refs_dir = refs_dir
            pod_messages = [
                {**m, "content": self._refs_for_pod(story_id, m["content"])}
                if isinstance(m.get("content"), str)
                else m
                for m in messages
            ]
            argv, env, prompt = cc.build_cli_session(
                resolved, key, pod_messages, cli_tools=cli_tools, max_turns=max_turns,
                max_output_tokens=max_output_tokens, effort=effort,
                # the pod builds its own graph under /tmp
                mcp_config=code_graph.pod_mcp_config_json(pods.REPO_DIR) if graph_on else None,
            )
            # the exec is bounded by timeout + margin, plus the snapshot sync
            self._set_watchdog_floor(story_id, timeout + pods.EXEC_MARGIN + 300.0)
            try:
                rc, out, err = await asyncio.to_thread(
                    pod_ex.run_cli_session, argv, env, prompt, timeout, Path(spec_root),
                    ceiling,
                )
            except pods.FallbackCapFull as e:
                self._requeue_fallback_wait(story_id, 0, note=getattr(e, "note", None))
                raise _HeadlessRequeued() from None
            except pods.PodUnavailable as e:
                # before the exec started: run locally (logged once by the pod),
                # unless pod mode or a fallback cap of 0 forbids it
                if pod_only:
                    self._wait_for_pod(story_id, str(e))
                    raise _HeadlessRequeued() from None
                if pods.local_fallback_disabled(settings):
                    self._requeue_fallback_wait(story_id, 0)
                    raise _HeadlessRequeued() from None
            except pods.PodRunLost as e:
                if self._requeue_pod_lost(story_id, str(e), pod_ex):
                    raise _HeadlessRequeued() from None
                if self._still_this_run(story_id, pod_ex):
                    self._fail_infrastructure(story_id, f"worker pod lost mid-run: {e}")
                raise _HeadlessAborted() from None
            else:
                if rc == 124:
                    raise GatewayError(
                        f"[{resolved.provider.id}] claude CLI timed out after {timeout:.0f}s"
                    )
                return cc.parse_cli_result(
                    resolved.provider.id, key, rc, out, err, model=resolved.canonical,
                    max_output_tokens=max_output_tokens, output_setting=output_setting,
                )
            finally:
                self._clear_watchdog_floor(story_id)
        mcp_config = (
            await self._graph_mcp(story_id, spec_root, spec_tag)
            if spec_root and cli_tools
            else None
        )
        return await cc.run_cli_agent(
            resolved, key, messages, cwd=spec_root, cli_tools=cli_tools,
            max_turns=max_turns, max_output_tokens=max_output_tokens,
            timeout=timeout, effort=effort, mcp_config=mcp_config,
            add_dirs=[str(refs_dir)] if refs_dir else None, token_ceiling=ceiling,
            output_setting=output_setting,
        )

    async def _one_shot_turn(
        self, story_id, model, messages, settings, *, timeout, max_output_tokens,
        effort=None,
    ) -> tuple[AgentResult, bool]:
        """One tool-less gateway.stream_chat call (non-CLI spec, spec nudge and
        review turns). Deltas go to story_log. Returns (result, timed_out):
        `timed_out` only when `timeout` expired, with an empty incomplete result."""
        parts: list[str] = []
        usage: Usage | None = None

        async def stream() -> None:
            nonlocal usage
            # effort is only forwarded when set: gateways without an effort
            # parameter never see the kwarg
            extra = {"effort": effort} if effort is not None else {}
            async for event in self.gateway.stream_chat(
                model=model,
                messages=messages,
                tools=None,
                max_output_tokens=max_output_tokens,
                **extra,
            ):
                if isinstance(event, Delta):
                    parts.append(event.text)
                    bus.publish("story_log", {"story_id": story_id, "text": event.text})
                elif isinstance(event, Usage):
                    usage = event

        try:
            await asyncio.wait_for(stream(), timeout=timeout or None)
        except TimeoutError:
            return AgentResult("", usage, 1, 0, complete=False), True
        text = "".join(parts)
        return (
            AgentResult(
                text,
                usage,
                1,
                0,
                complete=_meaningful(text)
                and (usage is None or (usage.finish_reason or "").lower() != "length"),
                tokens=(usage.prompt_tokens + usage.completion_tokens) if usage else 0,
            ),
            False,
        )

    @staticmethod
    def _deps_met(db: Session, story: Story) -> bool:
        for dep_id in json.loads(story.depends_on or "[]"):
            dep = db.get(Story, dep_id)
            if dep is None or dep.status != StoryStatus.DONE:
                return False
        return True

    @staticmethod
    def _story_refs_ready(db: Session, story: Story) -> bool:
        """True when every `story:` ref points at a story with an approved,
        non-empty spec; otherwise the story stays queued, with one wait note."""
        body = story_refs.ref_wait_reason(db, story)
        if body is None:
            return True
        seen = db.exec(
            select(StoryNote.id).where(StoryNote.story_id == story.id, StoryNote.body == body)
        ).first()
        if seen is None:
            db.add(StoryNote(story_id=story.id, body=body, author="fubala"))
            db.commit()
        return False

    async def _stage_refs(self, story_id: str, ref_list: list[str]) -> str:
        """Stage the story's refs (app/refs.py) for this run and return the
        "References" prompt block ("" when it has none). An unstageable ref
        fails the story naming it: a run never silently goes without one."""
        try:
            with Session(self.engine) as db:
                ref_list = story_refs.with_project_repos(db, story_id, ref_list)
        except story_refs.RefError as e:
            self._fail(story_id, str(e))
            raise _HeadlessAborted() from None
        if not ref_list:
            return ""
        try:
            directory, manifest = await asyncio.to_thread(
                story_refs.stage, self.engine, story_id, ref_list
            )
        except story_refs.RefError as e:
            self._fail(story_id, str(e))
            raise _HeadlessAborted() from None
        self._refs[story_id] = (directory, manifest)
        listing = "; ".join(f"{m['ref']} @ {m['sha'][:12] or 'approved spec'}" for m in manifest)
        body = f"refs staged: {listing}"
        with session_scope(self.engine) as db:
            last = db.exec(
                select(StoryNote)
                .where(StoryNote.story_id == story_id, StoryNote.body.startswith("refs staged: "))
                .order_by(StoryNote.created_at.desc(), StoryNote.id.desc())
            ).first()
            if last is None or last.body != body:
                db.add(StoryNote(story_id=story_id, body=body, author="fubala"))
        return story_refs.prompt_block(directory, manifest)

    def _refs_dir(self, story_id: str) -> Path | None:
        staged = self._refs.get(story_id)
        return staged[0] if staged else None

    def _refs_for_pod(self, story_id: str, text: str) -> str:
        """`text` with the local refs directory renamed to where the pod has it."""
        directory = self._refs_dir(story_id)
        return text.replace(str(directory), pods.REFS_DIR) if directory else text

    def _project_roots(self, project_id: str | None) -> tuple[str | None, list[str], str | None]:
        """(root, extra_roots, project_id) for a story's project."""
        if not project_id:
            return None, [], None
        with Session(self.engine) as db:
            project = db.get(Project, project_id)
            if project is None:
                return None, [], None
            extras = json.loads(project.extra_paths or "[]")
            return project.root, extras, project.id

    def _code_graph_project(self, story_id: str) -> tuple[str | None, bool]:
        """(project id, code_graph_enabled) of a story's project; NULL = off."""
        with Session(self.engine) as db:
            story = db.get(Story, story_id)
            project_id = story.project_id if story else None
            project = db.get(Project, project_id) if project_id else None
            return project_id, bool(project and project.code_graph_enabled)

    async def _graph_mcp(
        self,
        story_id: str,
        worktree: Path | str,
        tag: str | None = None,
        rebuild: bool = False,
    ) -> str | None:
        """Inline --mcp-config JSON for a CLI session in `worktree`, or None
        (setting off, or the bounded graph build failed: the session runs
        without MCP). `rebuild`: for a resumed session, whatever the setting."""
        if not rebuild and not self._code_graph_project(story_id)[1]:
            return None
        tree = Path(worktree)
        out = await asyncio.to_thread(code_graph.build, tree, code_graph.graph_dir(tag or story_id))
        if out is None:
            bus.publish(
                "story_log",
                {
                    "story_id": story_id,
                    "text": "[code-graph] build failed; "
                    + ("keeping the MCP config\n" if rebuild else "running without MCP\n"),
                },
            )
            return None
        return code_graph.mcp_config_json(tree, out)

    def _flash_model_for_provider(self, resolved) -> str | None:
        """The provider's cheapest (low-skill) model id, for the headless
        CLI's ANTHROPIC_SMALL_FAST_MODEL. Canonical form when found, else
        None (the headless module then falls back to `<model>-flash`)."""
        try:
            from .registry import TIERS  # noqa: F401  (tier names, unused)

            with Session(self.engine) as db:
                rows = db.exec(
                    select(ProviderModel).where(
                        ProviderModel.provider_id == resolved.provider.id,
                        ProviderModel.skill == "low",
                    )
                ).all()
            for row in rows:
                return f"{resolved.provider.id}/{row.model_id}"
        except Exception:  # noqa: BLE001 - a hint, never a hard dependency
            return None
        return None

    # ---- push delivery: keep the project root current with the remote ------
    #
    # A push project's stories are specced, coded and verified against the
    # project ROOT checkout, but the truth lives on the remote default branch
    # (root branch may be fubala/integration while origin/main advances). A
    # root left behind makes every story stale before it starts, so the runner
    # re-syncs it at the three points where staleness would leak in: spec
    # entry, worktree creation, and take-in-before-verify. Best-effort by
    # contract: a root that cannot be brought current is warned about (a note
    # authored "fubala", excluded from reject feedback) and the story runs on
    # local HEAD anyway — a remote problem never fails a story.

    def _sync_push_root(self, project_id: str | None, story_id: str, project_root: str) -> None:
        """Fetch + fast-forward the root, but only for push projects.

        merge-delivery projects never touch the network here: their root is
        the workspace of record, and an unexpected fetch/ff would be a
        behaviour change nobody asked for."""
        if not project_id or not project_root:
            return
        with Session(self.engine) as db:
            project = db.get(Project, project_id)
            if project is None or (
                project.delivery or ProjectDelivery.MERGE
            ) != ProjectDelivery.PUSH:
                return
            primary = db.get(Repo, project.primary_repo_id) if project.primary_repo_id else None
            if primary is not None:
                db.expunge(primary)
            from .forge import ForgeUnsupported, forge_for

            try:
                forge = forge_for(project)
            except ForgeUnsupported:
                forge = None
            token_file = project.pr_token_file
            api_base = project.pr_api_base or ""
        sync_env: dict[str, str] | None = None
        token_error = ""
        if forge is not None and token_file:
            try:
                sync_env = (
                    forge.push_env(api_base, forge_errors.read_token(token_file)) or None
                )
            except forge_errors.PullRequestError as e:
                token_error = f"push-sync: no credentials for fetch: {e}"
        if token_error:
            with session_scope(self.engine) as db:
                record_event(db, story_id, "note", {"warning": token_error, "by": "fubala"})
        outcome = None
        try:
            outcome = workspaces.sync_root(project_root, repo=primary, extra_env=sync_env)
        except Exception as e:  # sync_root never raises, but never say never
            outcome = workspaces.SyncOutcome("fetch_failed", f"sync crashed: {e}")
        if outcome.kind in ("ff", "up_to_date"):
            if outcome.kind == "ff":
                bus.publish(
                    "story_log",
                    {
                        "story_id": story_id,
                        "text": f"[push-sync] root fast-forwarded to {outcome.new[:12]}\n",
                    },
                )
            return
        message = f"push-sync: {outcome.message or outcome.kind}"
        with session_scope(self.engine) as db:
            record_event(db, story_id, "note", {"warning": message, "by": "fubala"})
        bus.publish(
            "story_log", {"story_id": story_id, "text": f"[push-sync] {message}\n"}
        )

    def _story_target(self, story_id: str) -> tuple[str | None, str | None, Repo | None]:
        """(target branch, delivery, primary repo row) of a story in a
        prototype epic; (None, None, None) without a target. A target with a
        writable extra repo is refused: the branch would exist in one repo."""
        with Session(self.engine) as db:
            story = db.get(Story, story_id)
            target = story_target_branch(db, story) if story else None
            project = db.get(Project, story.project_id) if target and story.project_id else None
            if not target or project is None:
                return None, None, None
            extra_ids = json.loads(project.extra_repo_ids or "[]")
            extras = db.exec(select(Repo).where(Repo.id.in_(extra_ids))).all() if extra_ids else []
            writable = [r.name for r in extras if r.write_allowed]
            if writable:
                raise workspaces.WorkspaceError(
                    f"prototype stories do not support writable extra repos ({', '.join(writable)})"
                )
            primary = db.get(Repo, project.primary_repo_id) if project.primary_repo_id else None
            if primary is not None:
                db.expunge(primary)
            return target, project.delivery or ProjectDelivery.MERGE, primary

    def _ensure_target_remote_ref(
        self, project_id: str | None, story_id: str, project_root: str, target: str | None
    ) -> None:
        """Fetch origin/<target> for the story's checkouts; a failure is a note,
        never a failed story."""
        primary = None
        sync_env: dict[str, str] | None = None
        with Session(self.engine) as db:
            project = db.get(Project, project_id) if project_id else None
            if project is not None:
                primary = (
                    db.get(Repo, project.primary_repo_id) if project.primary_repo_id else None
                )
                if primary is not None:
                    db.expunge(primary)
                from .forge import project_push_env

                sync_env = project_push_env(project)
        message = workspaces.ensure_target_remote_ref(
            project_root, target, repo_row=primary, extra_env=sync_env
        )
        if message:
            message = f"target-ref: {message}"
            with session_scope(self.engine) as db:
                record_event(db, story_id, "note", {"warning": message, "by": "fubala"})
            bus.publish(
                "story_log", {"story_id": story_id, "text": f"[target-ref] {message}\n"}
            )
        if not target:
            return
        # a prototype story may merge the default branch: its pod gets that ref
        message = workspaces.ensure_target_remote_ref(
            project_root, None, repo_row=primary, extra_env=sync_env
        )
        if not message:
            return
        message = (
            f"default-ref: {message}; the story continues, origin/<default> in the pod "
            "is the last known tip or missing"
        )
        with session_scope(self.engine) as db:
            record_event(db, story_id, "note", {"warning": message, "by": "fubala"})
        bus.publish("story_log", {"story_id": story_id, "text": f"[default-ref] {message}\n"})

    def _record_take_in(
        self,
        story_id: str,
        phase: str,
        head_from: str,
        head_to: str,
        base_from: str | None,
        base_to: str | None,
    ) -> None:
        """A note for a take-in of the base that moved the story's head."""
        if head_from == head_to:
            return
        with session_scope(self.engine) as db:
            record_event(
                db,
                story_id,
                "note",
                {
                    "phase": phase,
                    "head_from": head_from,
                    "head_to": head_to,
                    "base_ref_from": base_from,
                    "base_ref_to": base_to,
                    "feedback": False,
                },
            )

    async def _sync_push_root_async(
        self, project_id: str | None, story_id: str, project_root: str
    ) -> None:
        """Off-the-event-loop wrapper: sync is git I/O (fetch can take the
        full 60s _git timeout on a slow remote)."""
        await asyncio.to_thread(self._sync_push_root, project_id, story_id, project_root)

    # -- automatic land-conflict rounds ----------------------------------

    async def _pickup_conflict_rounds(self) -> None:
        """Start a task for every landing story with a pending conflict round
        and no live task: new rounds, and rounds a restart cut off. The cap
        follows the round's newest phase marker: none (coder part) parks past
        `CONFLICT_ROUND_DEADLINE_S` from the pending note; coder-done (waiting
        for a test slot) has no cap, nor has run-wait (the wait for the old
        head's CI run caps itself); verify-started parks past its
        `verify_timeout_s` + `CONFLICT_ROUND_VERIFY_GRACE_S` from the marker.
        A round without a pending note is parked too; tasks of stories that
        left the round (unland, cancel) are reaped."""
        now = utcnow()
        with Session(self.engine) as db:
            rows = db.exec(
                select(Story.id, Story.model).where(
                    Story.status == StoryStatus.LANDING,
                    Story.land_state.startswith(CONFLICT_ROUND_PREFIX),
                )
            ).all()
            ids = [sid for sid, _model in rows]
            # a held provider (probable Max limit) starts no round
            models = {sid: model or "" for sid, model in rows}
            started: dict[str, dict[str, Any]] = {
                sid: _conflict_round_phase(db, sid) for sid in ids
            }
        for sid, task in list(self._conflict_tasks.items()):
            if sid not in started:
                if not task.done():
                    task.cancel()
                    await asyncio.to_thread(procs.kill_story, sid)
                del self._conflict_tasks[sid]
        self._prune_provider_holds()
        for sid in ids:
            task = self._conflict_tasks.get(sid)
            phase = started[sid]
            at = phase["started"]
            marker = phase["marker"]
            marker_at = phase["marker_at"]
            part, cap, since = "coder", CONFLICT_ROUND_DEADLINE_S, at
            if marker is not None and (
                marker.get("conflict_round_pod_wait")
                or marker.get("conflict_round_pod_preparing")
            ):
                part, cap, since = "pod wait", None, None  # a pod wait has no cap
            elif marker is not None and marker.get("conflict_round_pod_ready"):
                since = marker_at  # the coder clock starts with the pod
            elif marker is not None and marker.get("conflict_round_coder_done"):
                part, cap, since = "slot wait", None, None  # a slot wait has no cap
            elif marker is not None and marker.get("conflict_round_run_wait"):
                part, cap, since = "run wait", None, None
            elif marker is not None:
                part, since = "verify", marker_at
                cap = int(marker.get("verify_timeout_s") or 0) + CONFLICT_ROUND_VERIFY_GRACE_S
            if at is None or (
                cap is not None and since is not None and (now - since).total_seconds() > cap
            ):
                if task is not None and not task.done():
                    task.cancel()
                await asyncio.to_thread(procs.kill_story, sid)
                if at is None:
                    self._park_conflict_round(
                        sid, "land failed: conflict round exceeded "
                        f"{CONFLICT_ROUND_DEADLINE_S} s (started unknown)"
                    )
                    continue
                if part == "verify":
                    coder_s = phase["coder_elapsed_s"]
                    verify_s = int((now - marker_at).total_seconds())
                else:
                    coder_s, verify_s = int((now - since).total_seconds()), 0
                self._park_conflict_round(
                    sid,
                    f"land failed: conflict round exceeded {cap} s in the {part} part "
                    f"(coder {coder_s} s, verify {verify_s} s; started {at.isoformat()})",
                    extra={
                        "timed_out_part": part,
                        "coder_elapsed_s": coder_s,
                        "verify_elapsed_s": verify_s,
                    },
                )
                continue
            if (
                (task is None or task.done())
                and self._hold_for(models[sid]) is None
                and time.monotonic() >= self._conflict_retry_at.get(sid, 0.0)
            ):
                self._conflict_tasks[sid] = asyncio.create_task(
                    self._run_conflict_round(sid)
                )

    async def _park_landing_orphans(self) -> None:
        """Park landing stories that have no PR, no train batch and no land
        step in progress; conflict rounds belong to the pickup."""
        from .routers import stories as stories_router  # noqa: PLC0415

        now = utcnow()
        reason = "land failed: landing without a pull request (no land step in progress)"
        with session_scope(self.engine) as db:
            rows = db.exec(
                select(Story).where(
                    Story.status == StoryStatus.LANDING,
                    Story.pr_index == None,  # noqa: E711
                    Story.train_batch_id == None,  # noqa: E711
                )
            ).all()
            for story in rows:
                state = story.land_state or ""
                if state.startswith(CONFLICT_ROUND_PREFIX):
                    continue
                if story.id in stories_router._APPROVES_IN_FLIGHT:
                    continue
                stamp = stories_router._approving_stamp(state)
                if stamp is not None and (now - stamp[0]).total_seconds() < 120:
                    continue
                prev = story.status
                story.status = StoryStatus.HUMAN_REVIEW
                story.land_state = None
                story.error = reason
                story.updated_at = now
                record_event(db, story.id, "note", {"reason": reason, "by": "fubala"})
                record_event(
                    db,
                    story.id,
                    "status",
                    {"from": prev, "to": story.status, "landing": True, "error": reason},
                )
                db.add(story)
                db.commit()
                bus.publish("story", {"story": story_payload(story)})

    async def _run_conflict_round(self, story_id: str) -> None:
        try:
            await self._conflict_round(story_id)
        except asyncio.CancelledError:
            raise  # shutdown: land_state keeps the round pending for the boot pickup
        except _ConflictRoundHeld:
            return  # provider held or no pod: land_state keeps the round pending
        except Exception as e:  # noqa: BLE001 - a round never leaves the story hanging
            log.exception("conflict round for story %s failed", story_id)
            self._park_conflict_round(
                story_id, f"land failed: conflict round crashed: {redact_secrets(str(e))}"
            )
        finally:
            executor = self._conflict_executors.pop(story_id, None)
            if executor is not None:
                self._close_executor(executor)
            self._executor_errors.pop(story_id, None)

    def _hold_conflict_round(self, story_id: str, cause: str, *, lost: bool = False) -> None:
        """No pod for the round: note why (once per reason), retry later.
        Always raises _ConflictRoundHeld."""
        reason = redact_secrets(f"{POD_WAIT_PREFIX}: {cause}")
        key = _pod_wait_key(reason)
        with session_scope(self.engine) as db:
            if lost or _conflict_round_value(db, story_id, "pod_wait_key") != key:
                data = {"conflict_round_pod_wait": reason, "reason": reason, "by": "fubala"}
                data["pod_wait_key"] = key
                if lost:
                    data["conflict_round_pod_lost"] = True
                record_event(db, story_id, "note", data)
                db.add(StoryNote(story_id=story_id, body=reason[:8192], author="fubala"))
        self._conflict_pod_waiting(story_id)  # a repeat writes no note
        self._conflict_retry_at[story_id] = time.monotonic() + CONFLICT_ROUND_POD_RETRY_S
        raise _ConflictRoundHeld()

    def _conflict_pod_waiting(self, story_id: str) -> None:
        """From here the round waits for a pod: no deadline runs."""
        with Session(self.engine) as db:
            marker = _conflict_round_phase(db, story_id)["marker"] or {}
        if not (
            marker.get("conflict_round_pod_wait") or marker.get("conflict_round_pod_preparing")
        ):
            self._conflict_marker(story_id, {"conflict_round_pod_preparing": True})

    async def _conflict_prepare(self, story_id: str, executor: pods.PodExecutor) -> None:
        """Get the round its pod, the first or a replacement. The wait has no
        deadline; the coder clock restarts once the pod is there."""
        if executor.pod_name is not None and executor.node_name is not None:
            return
        self._conflict_pod_waiting(story_id)
        try:
            await asyncio.to_thread(executor.prepare)
        except (pods.PodUnavailable, pods.FallbackCapFull) as e:
            self._hold_conflict_round(story_id, str(e))
        self._conflict_marker(story_id, {"conflict_round_pod_ready": True})

    def _conflict_pod_lost(self, story_id: str, error: str) -> None:
        """A pod lost mid-session holds the round once; the second loss raises
        WorkspaceError, which parks it."""
        with Session(self.engine) as db:
            again = _conflict_round_value(db, story_id, "conflict_round_pod_lost")
        if again:
            raise workspaces.WorkspaceError(f"worker pod lost mid-run: {error}")
        self._hold_conflict_round(story_id, f"worker pod lost mid-run: {error}", lost=True)

    async def _conflict_pod(self, story_id: str) -> pods.PodExecutor:
        """The round's own worker pod, prepared inside a short model slot."""
        executor = self._make_executor(story_id, asyncio.get_running_loop())
        if executor is None:
            self._hold_conflict_round(story_id, self._pod_reason(story_id))
        self._conflict_executors[story_id] = executor
        self._conflict_pod_waiting(story_id)  # the slot wait is part of it
        async with self._model_slot(story_id):
            await self._conflict_prepare(story_id, executor)
        return executor

    async def _wait_for_old_run(
        self, story_id: str, project_root: str, pushed_sha: str | None
    ) -> None:
        """Before a conflict round moves the PR head: wait while the CI run of
        the old head is queued or running. Its land job would test the new head
        and leave the pending row of the new head's run without an end."""
        from .forge import ForgeUnsupported, forge_for, project_push_env

        with Session(self.engine) as db:
            story = db.get(Story, story_id)
            project = db.get(Project, story.project_id) if story and story.project_id else None
            if project is None or not (
                project.pr_api_base and project.pr_repo and project.pr_token_file
            ):
                return
            repo = (
                db.get(Repo, project.primary_repo_id) if project.primary_repo_id else None
            )
            if repo is not None:
                db.expunge(repo)
            try:
                forge = forge_for(project)
                token = forge_errors.read_token(project.pr_token_file)
                env = project_push_env(project)
            except (ForgeUnsupported, forge_errors.PullRequestError):
                return
            api_base, pr_repo = project.pr_api_base, project.pr_repo

        def running() -> bool:
            heads = {pushed_sha} if pushed_sha else set()
            if workspaces.has_origin(project_root):
                listed = workspaces._git_remote(
                    repo,
                    project_root,
                    "ls-remote",
                    "origin",
                    f"refs/heads/fubala/{story_id}",
                    extra_env=env,
                ).split()
                heads.update(listed[:1])
            for head in heads:
                run_id = forge.find_latest_workflow_run(api_base, pr_repo, token, head)
                if run_id is None:
                    continue
                run = forge.workflow_run(api_base, pr_repo, token, run_id)
                if run and run.get("status") in ("queued", "in_progress"):
                    return True
            return False

        deadline = time.monotonic() + CONFLICT_ROUND_RUN_WAIT_CAP_S
        waiting = False
        while True:
            try:
                if not await asyncio.to_thread(running):
                    return
            except (workspaces.WorkspaceError, forge_errors.TransientPullRequestError) as e:
                log.info("story %s: old CI run unknown: %s", story_id, redact_secrets(str(e)))
            except (ForgeUnsupported, forge_errors.PullRequestError) as e:
                log.info("story %s: not waiting for CI: %s", story_id, redact_secrets(str(e)))
                return
            if time.monotonic() >= deadline:
                break
            if not waiting:
                waiting = True
                self._conflict_marker(story_id, {"conflict_round_run_wait": True})
            await asyncio.sleep(CONFLICT_ROUND_RUN_WAIT_POLL_S)
        self._conflict_marker(
            story_id,
            {
                "reason": (
                    "the CI run of the old head did not end within "
                    f"{CONFLICT_ROUND_RUN_WAIT_CAP_S} s; pushing the new head anyway"
                )
            },
        )

    def _conflict_marker(self, story_id: str, data: dict[str, Any]) -> None:
        """A conflict-round phase marker note, same style as the pending note."""
        with session_scope(self.engine) as db:
            record_event(db, story_id, "note", {**data, "by": "fubala"})

    def _park_conflict_round(
        self,
        story_id: str,
        error: str,
        *,
        mode: str = "unknown",
        files: list[str] | None = None,
        landed_ids: list[str] | None = None,
        guard_rule: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """End a round at the code gate: the round's note (counted) carries
        the park reason where a success says "re-landing"."""
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None or story.status != StoryStatus.LANDING:
                return
            pending = _pending_conflict_note(db, story_id)
            rnd = int((story.land_state or ":0").rsplit(":", 1)[-1] or 0)
            files = files if files is not None else list(pending.get("files") or [])
            landed_ids = (
                landed_ids if landed_ids is not None else list(pending.get("landed_ids") or [])
            )
            record_event(
                db,
                story_id,
                "note",
                {
                    "reason": _conflict_note_text(files, landed_ids, mode, error),
                    "conflict_round": True,
                    "round": rnd,
                    "files": files,
                    "landed_ids": landed_ids,
                    "mode": mode,
                    "outcome": "parked",
                    "park_reason": error,
                    "guard_rule": guard_rule,
                    "by": "fubala",
                    **(extra or {}),
                },
            )
            prev = story.status
            story.status = StoryStatus.HUMAN_REVIEW
            story.error = error
            story.land_state = None
            record_event(
                db,
                story_id,
                "status",
                {"from": prev, "to": story.status, "landing": True, "error": error},
            )
            story.updated_at = utcnow()
            db.add(story)
            db.commit()
            bus.publish("story", {"story": story_payload(story)})

    def _park_head_guard(
        self,
        story_id: str,
        e: workspaces.HeadGuardError,
        files: list[str],
        landed_ids: list[str],
        mode: str = "unknown",
        guard_rule: str | None = None,
    ) -> None:
        """Park a conflict round whose head is not the story's own; nothing is pushed."""
        with session_scope(self.engine) as db:
            record_event(db, story_id, "note", _head_guard_note(e))
        self._park_conflict_round(
            story_id,
            e.error,
            mode=mode,
            files=files,
            landed_ids=landed_ids,
            guard_rule=guard_rule,
        )

    async def _conflict_coder_round(
        self,
        story_id: str,
        project_root: str,
        wt: Path,
        prompt: str,
        resolved: list[str] | None = None,
    ) -> None:
        """One headless coder round in the merged worktree (pod mode: in the
        round's pod; `resolved` = paths already regenerated here). Anything but
        a clean finish raises WorkspaceError (the round parks)."""
        with Session(self.engine) as db:
            story = db.get(Story, story_id)
            model = (story.model if story else None) or ""
        settings_now = load_settings(self.engine)
        base_url: str | None = None
        api_key: str | None = None
        small_fast: str | None = None
        limit_reset_tz = "UTC"
        oauth = False
        try:
            info = self.registry.resolve(model)
            oauth = info.provider.kind == "claude_code"
            base_url = None if oauth else info.provider.base_url
            api_key = self.registry.effective_key(info.provider)
            small_fast = self._flash_model_for_provider(info)
            limit_reset_tz = limit_reset_zone(info.provider)
        except UnknownModelError:
            pass
        config = headless_exec.HeadlessConfig(
            base_url=base_url,
            api_key=api_key,
            model=model,
            small_fast_model=small_fast,
            max_turns=int(settings_now.get("tools_max_calls", 40) or 40),
            timeout_seconds=float(
                settings_now.get("headless_timeout_seconds")
                or headless_exec.HEADLESS_TIMEOUT_DEFAULT
            ),
            artifacts_dir=str(data_dir_for_artifacts()),
            limit_reset_tz=limit_reset_tz,
            oauth=oauth,
            effort=(settings_now.get("code_effort") or None) if oauth else None,
        )

        def on_stream(payload: dict[str, Any]) -> None:
            publish_activity(
                self.engine,
                story_id,
                "headless_stream",
                {**payload, "phase": "coder", "executor": StoryExecution.HEADLESS},
            )

        pod_ex = self._conflict_executors.get(story_id)
        if pod_ex is None:
            if self._pod_mode():
                self._hold_conflict_round(story_id, self._pod_reason(story_id))
            async with self._model_slot(story_id):
                outcome = await asyncio.to_thread(
                    headless_exec.run_code_stage,
                    story_id=story_id,
                    worktree=wt,
                    prompt=headless_exec.with_rules(prompt),
                    config=config,
                    on_event=on_stream,
                )
        else:
            target = self._story_target(story_id)[0]
            pod_ex.target_branch = target
            merge_head = await asyncio.to_thread(workspaces.merge_head_sha, wt)
            async with self._model_slot(story_id):
                await asyncio.to_thread(
                    pod_ex.drop_if_ended, pods.EXEC_MARGIN + config.timeout_seconds
                )
                await self._conflict_prepare(story_id, pod_ex)
                try:
                    outcome = await asyncio.to_thread(
                        pod_ex.run_headless,
                        headless_exec.with_rules(prompt),
                        config,
                        on_stream,
                        workspace=wt,
                        project_root=project_root,
                        commit_message=_take_in_subject(story_id, target),
                        on_artefacts=_artefact_note_writer(self, story_id),
                        base_ref=_story_base_ref(self, story_id),
                        merge_head=merge_head,
                        resolved=resolved or [],
                    )
                except workspaces.ConflictMarkersRefused:
                    return  # the local merge is still open: the caller parks it
                except (pods.PodUnavailable, pods.FallbackCapFull) as e:
                    self._hold_conflict_round(story_id, str(e))
                except pods.PodRunLost as e:
                    self._conflict_pod_lost(story_id, str(e))
                except pods.PodWorkLost as e:
                    raise workspaces.WorkspaceError(
                        "coder work did not reach the story branch: " + ", ".join(e.paths)
                    ) from None
                finally:
                    self._report_side_work(story_id, pod_ex, headless_exec.run_secrets(config))
        if (
            outcome.outcome == "transient"
            and outcome.transient_kind == "unrecognized_model"
            and self._handle_unrecognized_model(
                story_id, model, outcome.reason or "", landing=True
            )
        ):
            raise _ConflictRoundHeld()
        if outcome.outcome != "ok":
            raise workspaces.WorkspaceError(
                f"coder round {outcome.outcome}: {redact_secrets(str(outcome.reason or ''))}"
            )

    async def _conflict_round(self, story_id: str) -> None:
        """One automatic conflict round: take current main into the story
        branch, resolve (clean merge, or one coder round), verify once, check
        the resolution mechanically, re-land. Idempotent across restarts: the
        round's note is written only once its outcome is known."""
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if (
                story is None
                or story.status != StoryStatus.LANDING
                or not (story.land_state or "").startswith(CONFLICT_ROUND_PREFIX)
            ):
                return
            if _landing_held(db, story):
                return
            project_id = story.project_id
            title = story.title
            old_base = story.base_ref
            pending = _pending_conflict_note(db, story_id)
            phase = _conflict_round_phase(db, story_id)
            pending_at = phase["started"]
            project = _gate_project(db, story)
            protected_globs = _glob_list(project.protected_globs if project else None)
            frozen_globs = _glob_list(project.frozen_globs if project else None)
            human_by = _human_code_approver(db, story_id)
            if human_by:
                guard_rule = f"frozen (human code approval: {human_by})"
                blocking = frozen_globs
            else:
                guard_rule = "protected+frozen (no human code approval)"
                blocking = protected_globs + frozen_globs
            regen_rules = _regen_rules(project.regenerate_on_conflict if project else None)
            verify_command, verify_timeout = resolve_verify_command(db, project_id, story.id)
            test_command = resolve_test_command(db, project_id)
            try:
                prior_verify = json.loads(story.verify_result or "{}")
            except ValueError:
                prior_verify = {}
            project_root = _story_project_root_for_diff(db, story)
            story_model = story.model
            pushed_sha = story.pushed_sha
            approved_sha = story.approved_sha
        if not approved_sha:
            # withdrawn (unland) or never given: nothing may land
            self._park_conflict_round(story_id, finish.UNAPPROVED)
            return
        proj_root, _extras, proj_id = self._project_roots(project_id)
        project_root = proj_root or project_root
        if not project_root:
            raise workspaces.WorkspaceError("no project root configured")
        pending_files = list(pending.get("files") or [])
        pending_ids = list(pending.get("landed_ids") or [])

        await self._sync_push_root_async(proj_id, story_id, project_root)
        target, target_delivery, _target_repo = self._story_target(story_id)
        await asyncio.to_thread(
            workspaces.set_story_target,
            project_root,
            story_id,
            workspaces.target_ref(target, target_delivery),
        )
        wt = await asyncio.to_thread(workspaces.restore_worktree, project_root, story_id)
        # a merge a restart cut off mid-coder: the coder starts again
        if await asyncio.to_thread(workspaces.merge_in_progress, wt):
            await asyncio.to_thread(self._abort_merge, story_id, wt)
        try:
            start_head = await asyncio.to_thread(
                workspaces.conflict_start_head, wt, story_id, pushed_sha
            )
        except workspaces.HeadGuardError as e:
            self._park_head_guard(story_id, e, pending_files, pending_ids)
            return
        # after a restart HEAD can already be the round's merge commit: the
        # review measures from the head the round first started at
        round_start = phase["start_head"]
        if not (
            round_start
            and await asyncio.to_thread(workspaces._is_ancestor, wt, round_start, "HEAD")
        ):
            round_start = start_head
            self._conflict_marker(story_id, {"conflict_round_start_head": round_start})
        main_head = await asyncio.to_thread(workspaces.target_head, project_root, story_id)
        landed_ids = await asyncio.to_thread(
            workspaces.landed_story_ids, project_root, old_base, story_id, pending_ids
        )
        pod_ex = await self._conflict_pod(story_id) if self._pod_mode() else None
        coder_since = utcnow() if pod_ex is not None else pending_at
        head_from = await asyncio.to_thread(workspaces.worktree_head, wt)
        conflicted, paths = await asyncio.to_thread(
            workspaces.take_in_main, project_root, story_id
        )

        async def note_take_in() -> None:
            head_to = await asyncio.to_thread(workspaces.worktree_head, wt)
            self._record_take_in(
                story_id, "conflict-round-take-in", head_from, head_to, old_base, main_head
            )

        if not conflicted:
            await note_take_in()
        files = list(paths) or pending_files
        mode = "coder" if conflicted else "clean merge"

        def park(error: str) -> None:
            self._park_conflict_round(
                story_id,
                error,
                mode=mode,
                files=files,
                landed_ids=landed_ids,
                guard_rule=guard_rule,
            )

        outside: list[str] = []
        if conflicted:
            snapshot = await asyncio.to_thread(workspaces.stage0_blobs, wt)
            regen: list[str] = []
            rest: list[str] = []
            commands: list[str] = []
            for p in paths:
                rule = next((r for r in regen_rules if glob_matches_any(p, [r[0]])), None)
                if rule is None:
                    rest.append(p)
                    continue
                regen.append(p)
                if rule[1] not in commands:
                    commands.append(rule[1])
            if regen:
                mode = "regenerate" if not rest else "regenerate+coder"
                # main's side first, so the tree is consistent for the command
                for p in regen:
                    await asyncio.to_thread(
                        workspaces._git, wt, "checkout", "--theirs", "--", p, ok_codes=(0, 1)
                    )
                for command in commands:
                    async with self._test_slot(story_id):
                        rc, output = await asyncio.to_thread(
                            _run_verify_command,
                            wt,
                            command,
                            verify_timeout,
                            project_root,
                            story_id,
                            allow_local=True,  # still on the server in every mode
                        )
                    if rc != 0:
                        park(
                            f"land failed: regenerate command failed (exit {rc}): "
                            + redact_secrets(trim_output(output))
                        )
                        return
                for p in regen:
                    await asyncio.to_thread(workspaces._git, wt, "add", "-A", "--", p)
            excerpts = []
            for p in rest[:10]:
                excerpt = await asyncio.to_thread(_conflict_hunks, wt, p)
                if not excerpt:
                    excerpt = await asyncio.to_thread(
                        workspaces.markers_excerpt, project_root, story_id, p
                    )
                excerpts.append(f"### {p}\n```\n{excerpt}\n```")
            prompt = _conflict_round_prompt(
                title, rest, excerpts, target or "main", verify_command
            )
            if rest:
                await self._conflict_coder_round(
                    story_id,
                    project_root,
                    wt,
                    prompt,
                    **({"resolved": regen} if pod_ex is not None else {}),
                )
            unresolved = await asyncio.to_thread(
                workspaces.unmerged, project_root, story_id, paths
            )
            if unresolved:
                park(
                    "land failed: conflict resolution left unresolved paths: "
                    + ", ".join(unresolved)
                )
                return
            await asyncio.to_thread(
                workspaces.commit,
                project_root,
                story_id,
                _take_in_subject(story_id, target),
            )
            await note_take_in()
            await self._push_round(story_id)
            if await asyncio.to_thread(workspaces.merge_in_progress, wt):
                park("land failed: conflict resolution could not be committed")
                return
            final = await asyncio.to_thread(workspaces.stage0_blobs, wt, "HEAD")
            outside = sorted(
                p
                for p in set(snapshot) | set(final)
                if p not in paths and snapshot.get(p) != final.get(p)
            )
        if outside:
            park(
                "land failed: conflict resolution touched files outside the conflict set: "
                + ", ".join(outside)
            )
            return
        frozen = [p for p in paths if glob_matches_any(p, blocking)]
        if frozen:
            kind = "frozen" if human_by else "protected/frozen"
            park(f"land failed: conflict resolution touched {kind}: " + ", ".join(frozen))
            return

        rc, output = 0, "no verify command configured"
        scope, selected, ran_command, attempts = "full", [], verify_command, 0
        if verify_command:
            scope, selected = await asyncio.to_thread(
                _conflict_verify_scope,
                conflicted,
                paths,
                test_command,
                prior_verify,
                wt,
            )
            ran_command = (
                review_evidence.scope_command(test_command, selected)
                if scope == "touched"
                else verify_command
            )
            # the coder clock stops before any slot wait; the verify clock
            # starts inside the slot (see _pickup_conflict_rounds)
            coder_s = int((utcnow() - coder_since).total_seconds()) if coder_since else 0
            self._conflict_marker(
                story_id, {"conflict_round_coder_done": True, "coder_elapsed_s": coder_s}
            )
            reused = None
            if pod_ex is not None:
                # a green verify of this command and tree is not run again
                current = await self._worktree_tree(wt)
                with Session(self.engine) as db:
                    stored = _conflict_round_value(db, story_id, "conflict_round_verified")
                if stored and current and (stored["command"], stored["tree"]) == (
                    ran_command,
                    current,
                ):
                    reused, output, attempts = stored, stored["output"], stored["attempts"]
            while reused is None:
                async with self._test_slot(story_id):
                    if pod_ex is not None:
                        await asyncio.to_thread(
                            pod_ex.drop_if_ended, pods.EXEC_MARGIN + verify_timeout
                        )
                        await self._conflict_prepare(story_id, pod_ex)
                    self._conflict_marker(
                        story_id,
                        {
                            "conflict_round_verify_started": True,
                            "verify_timeout_s": int(verify_timeout),
                        },
                    )
                    attempts += 1
                    try:
                        rc, output = await asyncio.to_thread(
                            _run_verify_command,
                            wt,
                            ran_command,
                            verify_timeout,
                            project_root,
                            story_id,
                            pod_ex,
                            allow_local=pod_ex is None,
                        )
                    except pods.FallbackCapFull as e:
                        self._hold_conflict_round(story_id, self._pod_wait_cause(e))
                if rc != 124 or attempts > 1:
                    break
                with session_scope(self.engine) as db:
                    if _conflict_verify_retried(db, story_id):
                        break
                    record_event(
                        db,
                        story_id,
                        "note",
                        {"conflict_round_verify_retry": True, "by": "fubala"},
                    )
                # a fresh coder-done marker: the watchdog sees a slot wait
                self._conflict_marker(
                    story_id, {"conflict_round_coder_done": True, "coder_elapsed_s": coder_s}
                )
        tree = await self._worktree_tree(wt)
        ids, omitted = failed_tests(output) if rc != 0 else ([], 0)
        verify_result = {
            "passed": rc == 0,
            "command": ran_command,
            "exit_code": rc,
            "output": redact_secrets(trim_output(output)),
            "tree": tree,
            "failed_tests": [redact_secrets(i) for i in ids],
            "failed_tests_omitted": omitted,
            "conflict_round": True,
            "scope": scope,
            "attempts": attempts,
        }
        if scope == "touched":
            verify_result["tests"] = selected
        if rc != 0:
            self._store_verify_result(story_id, verify_result)
            park("land failed: conflict resolution verify red")
            return
        if pod_ex is not None and verify_command:
            self._conflict_marker(story_id, {"conflict_round_verified": verify_result})

        # AI review of the resolution delta; runs for every mode (a restart
        # after the merge commit re-runs the round as a clean merge)
        delta, story_diff = await asyncio.to_thread(
            workspaces.conflict_review_delta, project_root, story_id, round_start, files
        )
        if len(delta) > CONFLICT_REVIEW_MAX_DIFF_CHARS:
            park(
                "land failed: conflict review skipped: delta too large "
                f"(cap {CONFLICT_REVIEW_MAX_DIFF_CHARS} chars; large resolutions always "
                "park for a human)"
            )
            return
        try:
            verdict, reason = await self._conflict_delta_review(
                story_id, title, story_model, story_diff, delta,
                base=target or "main", files=files,
                **({"worktree": wt} if pod_ex is not None else {}),
            )
        except _ConflictRoundHeld:
            raise
        except Exception as e:  # noqa: BLE001 - any failure parks, never lands
            park(f"land failed: conflict review unavailable: {redact_secrets(str(e))}")
            return
        if verdict != "approved":
            park(f"land failed: conflict review rejected: {reason or 'no verdict'}")
            return

        await self._wait_for_old_run(story_id, project_root, pushed_sha)
        try:
            await asyncio.to_thread(workspaces.assert_first_parent, wt, start_head)
        except workspaces.HeadGuardError as e:
            self._park_head_guard(story_id, e, files, landed_ids, mode, guard_rule)
            return

        from fastapi import HTTPException

        from .routers.stories import _land_executed_story  # noqa: PLC0415

        merge_sha = await asyncio.to_thread(workspaces.worktree_head, wt)
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None or story.status != StoryStatus.LANDING:
                return
            if not story.approved_sha:  # withdrawn while the round ran
                park(finish.UNAPPROVED)
                return
            if _landing_held(db, story):
                return
            saved = (
                story.approved_by,
                story.base_ref,
                story.land_state,
                story.verify_result,
                story.error,
            )
            rnd = int((story.land_state or ":0").rsplit(":", 1)[-1] or 0)
            record_event(
                db,
                story_id,
                "note",
                {
                    "reason": _conflict_note_text(files, landed_ids, mode, None),
                    "conflict_round": True,
                    "round": rnd,
                    "files": files,
                    "landed_ids": landed_ids,
                    "mode": mode,
                    "outcome": "re-landing",
                    "merge_sha": merge_sha,
                    "park_reason": None,
                    "guard_rule": guard_rule,
                    "by": "fubala",
                },
            )
            story.base_ref = main_head
            story.verify_result = json.dumps(verify_result)
            story.land_state = None
            story.error = None
            story.approved_by = "auto (conflict round)"
            prev = story.status
            try:
                _land_executed_story(
                    self.engine,
                    None,
                    db,
                    story,
                    prev,
                    "auto (conflict round)",
                    conflict_round=True,
                )
            except HTTPException as e:
                if str(e.detail).startswith("landing paused"):
                    # drop the "re-landing" note and the field changes: a
                    # pause uses no round budget
                    db.rollback()
                    story = db.get(Story, story_id)
                    if story is not None:
                        (
                            story.approved_by,
                            story.base_ref,
                            story.land_state,
                            story.verify_result,
                            story.error,
                        ) = saved
                        db.add(story)
                        _landing_held(db, story)
                        db.commit()
                    return
                record_event(
                    db,
                    story_id,
                    "note",
                    {"reason": f"conflict round land failed: {e.detail}", "by": "fubala"},
                )
                db.commit()

    async def _conflict_delta_review(
        self,
        story_id: str,
        title: str,
        story_model: str | None,
        story_diff: str,
        delta: str,
        base: str = "main",
        files: list[str] | None = None,
        worktree: Path | None = None,
    ) -> tuple[str | None, str | None]:
        """One capped AI review of a conflict resolution: (verdict, reason).
        Raises when no model can be resolved or the call fails."""
        settings = load_settings(self.engine)
        model, error = self._phase_model(settings, "review_model", story_model)
        if error is not None or model is None:
            raise RuntimeError(error or "review_model: no model")
        effort = self._cli_effort(model, settings.get("review_effort"))
        system_prompt, user_prompt = _conflict_review_prompts(
            title, story_diff, delta, base, files
        )
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        pod_ex = self._conflict_executors.get(story_id)
        cli_target = (
            self._claude_code_target(model) if pod_ex is not None or self._pod_mode() else None
        )
        parts: list[str] = []
        try:
            if cli_target is None:
                async for event in self._stream(
                    model,
                    messages,
                    story_id,
                    effort,
                    max_output_tokens=CONFLICT_REVIEW_MAX_OUTPUT_TOKENS,
                ):
                    if isinstance(event, Delta):
                        parts.append(event.text)
            else:
                if pod_ex is None or worktree is None:
                    self._hold_conflict_round(story_id, self._pod_reason(story_id))
                timeout = float(settings.get("review_session_timeout_seconds") or 900)
                async with self._model_slot(story_id):
                    await asyncio.to_thread(pod_ex.drop_if_ended, pods.EXEC_MARGIN + timeout)
                    await self._conflict_prepare(story_id, pod_ex)
                    try:
                        turn = await self._pod_cli_session(
                            story_id, pod_ex, cli_target, messages, worktree,
                            cli_tools="", max_turns=None, timeout=timeout, effort=effort,
                            max_output_tokens=CONFLICT_REVIEW_MAX_OUTPUT_TOKENS,
                        )
                    except (pods.PodUnavailable, pods.FallbackCapFull) as e:
                        self._hold_conflict_round(story_id, str(e))
                    except pods.PodRunLost as e:
                        self._conflict_pod_lost(story_id, str(e))
                if turn.timed_out:
                    raise GatewayError(
                        f"[{cli_target[0].provider.id}] claude CLI timed out after {timeout:.0f}s"
                    )
                parts.append(turn.text)
        except OutputLimitError as e:
            raise OutputLimitError(
                f"answer over the output limit ({CONFLICT_REVIEW_MAX_OUTPUT_TOKENS}, "
                "CONFLICT_REVIEW_MAX_OUTPUT_TOKENS)",
                model=e.model,
            ) from None
        return parse_verdict("".join(parts))

    def _report_side_work(
        self, story_id: str, executor: pods.PodExecutor | None, secrets: tuple[str, ...]
    ) -> None:
        """Save and note what the round's pods hold outside the branch. Drains
        the executor's scans; never raises."""
        found = getattr(executor, "side_work", None)
        if not found:
            return
        executor.side_work = {}
        for item in (i for items in found.values() for i in items):
            try:
                patch = headless_exec._redact(item.patch, secrets)
                data = patch.encode("utf-8", "replace")
                path = _headless_artifact_path(
                    story_id, f"side-work-{hashlib.sha256(data).hexdigest()[:16]}.patch"
                )
                path.write_bytes(data)
                body = redact_secrets(
                    "Input for the reviewer: side work, not on the branch\n"
                    f"Source: {item.source}\nPatch: {path}\nPaths:\n"
                    + "\n".join(f"- {p}" for p in item.paths)
                ).strip()[:8192]
                self._side_work_reports.setdefault(story_id, {})[body] = None
                with session_scope(self.engine) as db:
                    seen = db.exec(
                        select(StoryNote.id).where(
                            StoryNote.story_id == story_id, StoryNote.body == body
                        )
                    ).first()
                    if seen is None:
                        db.add(StoryNote(story_id=story_id, body=body, author="fubala"))
                        record_event(
                            db,
                            story_id,
                            "note",
                            {
                                "coder_side_work": True,
                                "source": item.source,
                                "files": item.paths,
                                "patch_path": str(path),
                                "feedback": False,
                            },
                        )
            except Exception:  # noqa: BLE001 - a report never fails the round
                log.exception("side-work report for %s failed", story_id)

    def _stop_on_lost_work(
        self, story_id: str, lost: pods.PodWorkLost, secrets: tuple[str, ...]
    ) -> None:
        """Keep the diff (file and note) and fail the story as infrastructure."""
        patch = headless_exec._redact(lost.patch, secrets)
        stamp = utcnow().strftime("%Y%m%dT%H%M%S")
        path: Path | None = None
        try:
            target = _headless_artifact_path(story_id, f"{stamp}-lost-work.patch")
            target.write_bytes(patch.encode("utf-8", "replace"))
            path = target
        except OSError:
            log.exception("writing the lost-work patch of %s failed", story_id)
        body = redact_secrets(
            "Coder work did not reach the story branch.\nPaths:\n"
            + "\n".join(f"- {p}" for p in lost.paths)
            + f"\nPatch: {path or '(not saved)'}\n\n{patch}"
        )
        body = body.encode("utf-8", "replace")[:8192].decode("utf-8", "ignore")
        with session_scope(self.engine) as db:
            db.add(StoryNote(story_id=story_id, body=body, author="fubala"))
        self._fail_infrastructure(
            story_id,
            f"coder work did not reach the story branch ({len(lost.paths)} file(s)); "
            f"diff saved in {path or 'the story note'}",
            note_extra={
                "kind": "coder_work_lost",
                "files": lost.paths,
                "patch_path": str(path) if path else None,
            },
        )

    async def _execute_story(self, story_id: str) -> None:
        """The coder agent: spec in, working tree changes out (in a worktree)."""
        self._side_work_reports.pop(story_id, None)
        settings = load_settings(self.engine)
        policy = ToolPolicy.from_settings(settings)
        project_root = settings.get("project_root")
        if not policy.write_tools_enabled:
            raise workspaces.WorkspaceError(
                "execution is disabled — enable write tools in Settings → Application"
            )

        no_spec = False
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None or not (
                story.status == StoryStatus.EXECUTING
                or (story.status == StoryStatus.QUEUED and story_id in self._silent_pickup)
            ):
                self._note_exec_return(story_id, "entry status guard")
                return
            no_spec = not _has_spec(story)
            # per-story budget override (set at the spec gate): a big story's
            # coder may need more tool rounds than the app default. In-place,
            # before the toolbox/guarded below read it; None = inherit the
            # app's tools_max_calls setting. Spec/chat runs are untouched.
            if story.max_tool_calls is not None:
                policy.max_tool_calls = max(1, story.max_tool_calls)
            project_id = story.project_id
        if no_spec:
            self._fail(story_id, "no spec: run respec_story")
            self._note_exec_return(story_id, "no spec")
            return
        self._stop_if_held(story_id)
        # the branch moves of this attempt, undone when a limit stops it
        moved: dict[str, str | None] = {}

        def record_move(before: str, after: str, old_base: str | None) -> None:
            if before == after:
                return
            if moved.get("after") != before:  # first move, or a commit since
                moved.update(before=before, old_base=old_base)
            moved["after"] = self._undoable[story_id] = after

        # no session across the git awaits below (pool exhaustion, 12 Nov)
        proj_root, proj_extras, proj_id = self._project_roots(project_id)
        project_root = proj_root or project_root
        if not project_root:
            raise workspaces.WorkspaceError(
                "no project root configured — set one in Settings → Application"
            )
        # push delivery: bring the root current BEFORE forking a worktree
        # off it, or the story starts on stale code
        await self._sync_push_root_async(proj_id, story_id, project_root)
        target, target_delivery, target_repo = self._story_target(story_id)
        if target:
            await asyncio.to_thread(
                workspaces.ensure_target_branch,
                project_root,
                target,
                delivery=target_delivery,
                repo_row=target_repo,
            )
        # a push-delivery story whose failed land discarded its worktree
        # resumes on the pushed branch with the target merged in, never on a
        # fresh branch off main (the approved diff would be gone). A failure
        # fails the round: no fallback to a fresh worktree.
        resume_note: dict | None = None
        resume_base: str | None = None
        with Session(self.engine) as db:
            pushed_sha = db.get(Story, story_id).pushed_sha  # type: ignore[union-attr]
            prior_base = db.get(Story, story_id).base_ref  # type: ignore[union-attr]
            project = db.get(Project, proj_id) if proj_id else None
            push_delivery = (
                (target_delivery or (project.delivery if project else None))
                == ProjectDelivery.PUSH
            )
        if push_delivery and pushed_sha:
            resumed, resume_base, resume_status = await asyncio.to_thread(
                workspaces.resume_pushed_worktree,
                project_root,
                story_id,
                pushed_sha,
                workspaces.target_ref(target, target_delivery),
            )
            if resumed:
                if resume_status == "merged":
                    wt = workspaces.worktree_path(project_root, story_id)
                    head_from = workspaces._git(wt, "rev-parse", "HEAD^1").strip()
                    head_to = workspaces.worktree_head(wt)
                    record_move(head_from, head_to, prior_base)
                    self._record_take_in(
                        story_id, "resume-take-in", head_from, head_to, prior_base, resume_base
                    )
                resume_note = {
                    "resume_pushed": pushed_sha,
                    "merged_base": resume_base or resume_status,
                }
            else:
                # the worktree exists but an old reject may have reset it to
                # main: realign it to the remote branch or fail the round
                realign_primary = None
                realign_env: dict[str, str] | None = None
                with Session(self.engine) as db:
                    project = db.get(Project, proj_id) if proj_id else None
                    if project is not None:
                        if project.primary_repo_id:
                            realign_primary = db.get(Repo, project.primary_repo_id)
                            if realign_primary is not None:
                                db.expunge(realign_primary)
                        from .forge import project_push_env

                        realign_env = project_push_env(project)
                realigned, realign_base, realign_status, old_head = await asyncio.to_thread(
                    workspaces.realign_pushed_worktree,
                    project_root,
                    story_id,
                    pushed_sha,
                    workspaces.target_ref(target, target_delivery),
                    realign_primary,
                    realign_env,
                )
                if realigned:
                    wt = workspaces.worktree_path(project_root, story_id)
                    record_move(old_head, workspaces.worktree_head(wt), prior_base)
                    if realign_status == "merged":
                        self._record_take_in(
                            story_id,
                            "realign-take-in",
                            workspaces._git(wt, "rev-parse", "HEAD^1").strip(),
                            workspaces.worktree_head(wt),
                            prior_base,
                            realign_base,
                        )
                    resume_base = realign_base
                    resume_note = {
                        "resume_pushed": pushed_sha,
                        "merged_base": realign_base or realign_status,
                        "realigned_from": old_head,
                    }
        # git worktree add/del is seconds-slow: off the loop (thread), see
        # test_event_loop_responsiveness.py
        workspace_path, base, created_new = await asyncio.to_thread(
            workspaces.create,
            project_root,
            story_id,
            workspaces.target_ref(target, target_delivery),
        )
        await asyncio.to_thread(
            self._ensure_target_remote_ref, proj_id, story_id, project_root, target
        )
        memory_block, memory_ids = await self._memory_block(story_id, "coder")
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None:
                self._note_exec_return(story_id, "story row gone")
                return
            if created_new or not story.base_ref:
                # pin the fork point on first attempt — and re-pin whenever
                # the worktree was rebuilt (legacy cleanup, manual removal):
                # a stale pin would show already-merged main commits as the
                # coder's output (fubala-prompts/005)
                story.base_ref = base
            if resume_base:
                # the resume merged the target in: pin to it, or its commits
                # would show up as the coder's output
                story.base_ref = resume_base
            if resume_note:
                record_event(db, story_id, "note", resume_note)
            # a code-gate reject pins the branch head it rejected: the rerun
            # must prove it reacted (>=1 new non-merge commit) or park. Read
            # before any mutation of this round's history.
            code_reject_head = story.code_reject_head
            story.updated_at = utcnow()
            db.add(story)
            # the latest rejection reason (code reviewer or human), so a
            # retried coder run starts from the feedback instead of repeating
            # the same mistake. Read BEFORE this run records its own worktree
            # note: that note is the newest one once the session flushes, and
            # reading after it hid every rejection from the coder (23 Oct,
            # ems c6548d63 / 6c937c2e: three reworks ignored their feedback).
            prev_feedback = _coder_feedback(db, story_id)
            binding_notes = _binding_feedback_notes(db, story_id)
            # silent re-pickups repeat the same notes: write them on change only
            if binding_notes:
                seen_ids = [n[0] for n in binding_notes]
                if _latest_note_value(db, story_id, "coder_saw_feedback") != seen_ids:
                    record_event(
                        db, story_id, "note",
                        {"coder_saw_feedback": seen_ids, "feedback": False},
                    )
            wt_note = {"worktree": str(workspace_path), "base": base}
            if _latest_note_value(db, story_id, "worktree", wt_note) != wt_note:
                record_event(db, story_id, "note", wt_note)
            story_title, spec = story.title, story.spec
            if prev_feedback is None:
                # operator feedback may also be a plain note (as_feedback on
                # POST /notes): newest local note only — agent STATE logs
                # would flood the prompt
                local_note = db.exec(
                    select(StoryNote)
                    .where(StoryNote.story_id == story_id, StoryNote.author == "local")
                    .order_by(StoryNote.id.desc())
                ).first()
                if local_note is not None:
                    prev_feedback = f"(from {local_note.author}): {local_note.body}"
            # the human's code-gate objections, for the no-op retry round and
            # (later) the code review's per-point checklist
            reject_reasons = _code_gate_reasons(db, story_id) if code_reject_head else []
            prompt_parts = [
                "=== CODE REQUEST ===",
                f"# Story: {story.title}",
                "## Spec to implement",
                story.spec,
                _story_as_filed_section(story.title, story.description, story.acceptance),
            ]
            scope_block = scope_prompt_block(db, story.project_id)
            if scope_block:
                prompt_parts.append(scope_block)
            epic_scope_block = epic_scope_prompt_block(db, story.epic_id)
            if epic_scope_block:
                prompt_parts.append(epic_scope_block)
            if memory_block:
                prompt_parts.append(memory_block)
            if target:
                prompt_parts.append(
                    f"## Target branch\nThis story targets `{target}`; treat it as main."
                )
            if binding_notes:
                prompt_parts.append(_binding_notes_section(binding_notes))
            # operator steering written after the spec was approved, verbatim
            # and author/time-labelled: a coordinator can redirect the coder
            # mid-flight without rejecting (which would reset the pipeline).
            # Primary steering, so it sits right under the spec, before any
            # rework feedback. Capped at 8000 chars keeping the newest notes.
            operator_notes = _without_binding(
                _operator_notes_since(db, story_id), binding_notes
            )
            if operator_notes:
                prompt_parts.append(_coder_operator_notes_section(operator_notes))
            if prev_feedback:
                prompt_parts += [
                    "## Previous attempt feedback (fix this too)",
                    prev_feedback,
                ]
            # every human code-gate objection since the spec was approved,
            # verbatim: a later one-line AI rejection must not hide the
            # human's numbered points
            human_reasons = [r for r in _code_gate_reasons(db, story_id)
                             if not (prev_feedback and prev_feedback.endswith(f": {r}"))]
            if human_reasons:
                prompt_parts += [
                    "## Human reject reasons (every point must be addressed)",
                    *(f"{i}. {r}" for i, r in enumerate(human_reasons, 1)),
                ]
            story_project_id = story.project_id
            # the headless path names the concrete commands in its prompt rules
            verify_command, verify_timeout = resolve_verify_command(db, story_project_id, story.id)
            test_command = resolve_test_command(db, story_project_id)
            # the project's declared test command (run_tests): the coder must
            # know the exact command, not guess at uv flags/interpreters
            test_line = test_command_prompt_line(test_command)
            if test_line:
                prompt_parts.append(test_line)
            user_prompt = "\n".join(prompt_parts)
            model = story.model
            # captured inside the session: `story` is detached once the
            # block exits, and the headless branch needs the turn cap below
            story_max_turns = story.max_tool_calls
            ref_list = json.loads(story.refs or "[]")
            bus.publish(
                "story_log",
                {"story_id": story_id, "text": f"[coder] worktree {workspace_path.name}\n"},
            )

        await self._memory_given(story_id, "coder", memory_ids)
        refs_block = await self._stage_refs(story_id, ref_list)
        if refs_block:
            user_prompt += "\n" + refs_block
        if self._resumed_this_stage(story_id):
            user_prompt += "\n\n" + await self._resumed_code_section(
                story_id, workspace_path, True
            )
        refs_dir = self._refs_dir(story_id)

        async def green_suite_stands() -> bool:
            from .train import landing_tested

            with Session(self.engine) as db:
                project = db.get(Project, project_id) if project_id else None
                if not landing_tested(project):
                    return False
                command, _ = resolve_verify_command(db, project_id, story_id)
            if not await asyncio.to_thread(workspaces.behind_main, project_root, story_id):
                return False
            if await self._reusable_suite(story_id, workspace_path, command) is None:
                return False
            clean = await asyncio.to_thread(workspaces.merges_cleanly, project_root, story_id)
            return clean is True

        async def post_round_take_in() -> bool:
            """Take the base in after a coder round; False: the story is parked."""
            head_from = await asyncio.to_thread(workspaces.worktree_head, workspace_path)
            old_base = _story_base_ref(self, story_id)
            if not await take_in_main_and_resolve(keep_green=True):
                self._note_exec_return(story_id, "take-in-main unresolved")
                return False
            # concluding commit: after a coder-RESOLVED conflict MERGE_HEAD is
            # still set, so this is what finishes the merge; when git
            # auto-merged cleanly it already committed and this is a no-op
            # (empty status → commit() returns early)
            await asyncio.to_thread(
                workspaces.commit,
                project_root,
                story_id,
                _take_in_subject(story_id, target),
                base_ref=_story_base_ref(self, story_id),
            )
            head_to = await asyncio.to_thread(workspaces.worktree_head, workspace_path)
            if head_to != head_from:
                base_to = await asyncio.to_thread(
                    workspaces.merge_base_with_target, project_root, story_id
                )
                self._record_take_in(
                    story_id, "post-round-take-in", head_from, head_to, old_base, base_to
                )
            await self._push_round(story_id)
            return True

        async def take_in_main_and_resolve(*, keep_green: bool = False) -> bool:
            """Merge the project root's current HEAD into the story worktree.

            Returns True when the story may continue (merge clean, or
            conflicts the coder resolved). False means: terminal — the story
            is parked in human review with the conflicts named, and the caller
            must stop without committing or verifying.

            Exactly one resolution round: an agent loop over a conflict is
            worse than a human looking at it. Any git-level failure raises
            WorkspaceError (the story fails; we never merge blind). Main
            advancing during the later verify-fix loop is NOT re-taken —
            that small window is picked up by the next coder round.

            With `keep_green` (the post-round calls) a behind branch is left
            as it is when a green in-round suite covers its tree, the target
            merges cleanly and the landing tests the merged result."""
            # push delivery: take in the remote's current default tip, not a
            # stale local HEAD
            await self._sync_push_root_async(proj_id, story_id, project_root)
            if keep_green and await green_suite_stands():
                bus.publish(
                    "story_log",
                    {
                        "story_id": story_id,
                        "text": "[coder] base moved without a conflict; take-in skipped, "
                        "the green suite stands\n",
                    },
                )
                return True
            tip_before = await asyncio.to_thread(workspaces.worktree_head, workspace_path)
            old_base = _story_base_ref(self, story_id)
            conflicted, paths = await asyncio.to_thread(
                workspaces.take_in_main, project_root, story_id
            )
            if not conflicted:
                tip_after = await asyncio.to_thread(workspaces.worktree_head, workspace_path)
                record_move(tip_before, tip_after, old_base)
                return True
            bus.publish(
                "story_log",
                {
                    "story_id": story_id,
                    "text": f"[coder] merge with main conflicts: {', '.join(paths)}\n",
                },
            )
            with session_scope(self.engine) as db:
                record_event(
                    db,
                    story_id,
                    "note",
                    {"conflicts": paths, "phase": "merge-with-main"},
                )
            excerpt_blocks: list[str] = []
            for p in paths[:10]:
                excerpt = await asyncio.to_thread(
                    workspaces.markers_excerpt, project_root, story_id, p
                )
                excerpt_blocks.append(f"### {p}\n```\n{excerpt}\n```")
            excerpts = "\n\n".join(excerpt_blocks)
            conflict_prompt = _execute_conflict_prompt(
                story_title, paths, excerpts, target or "main"
            )
            try:
                await code_round(conflict_prompt)
            except _HeadlessRequeued:
                raise
            except (workspaces.WorkspaceError, GatewayError) as e:
                if isinstance(e, GatewayError) and _is_transient_error(str(e)):
                    raise
                msg = redact_secrets(str(e))
                with session_scope(self.engine) as db:
                    record_event(
                        db,
                        story_id,
                        "note",
                        {
                            "phase": "merge-with-main",
                            "conflicts": paths,
                            "conflict_round_error": msg,
                            "feedback": False,
                        },
                    )
                bus.publish(
                    "story_log",
                    {
                        "story_id": story_id,
                        "text": f"[coder] merge conflict round failed: {msg}\n",
                    },
                )
                self._finish(
                    story_id,
                    StoryStatus.HUMAN_REVIEW,
                    StoryStatus.EXECUTING,
                    error=(
                        "merge with main has conflicts: "
                        + ", ".join(paths)
                        + f" (conflict round failed: {msg})"
                    ),
                )
                return False
            unresolved = await asyncio.to_thread(
                # the take-in's conflicted paths are belt-and-braces: they are
                # story-touched by definition, but passing them keeps the
                # resolution round's check explicit
                workspaces.unmerged, project_root, story_id, paths
            )
            if unresolved:
                bus.publish(
                    "story_log",
                    {
                        "story_id": story_id,
                        "text": (
                            "[coder] merge conflicts unresolved after one round: "
                            f"{', '.join(unresolved)}\n"
                        ),
                    },
                )
                self._finish(
                    story_id,
                    StoryStatus.HUMAN_REVIEW,
                    StoryStatus.EXECUTING,
                    error="merge with main has conflicts: " + ", ".join(unresolved),
                )
                return False
            return True

        # ---- executor branch ------------------------------------------------
        #
        # headless: the CODE stage is one Claude Code CLI run in the
        # worktree. Everything after it — commit, take-in, vendored guard,
        # verify, review — is shared with the pump path. A headless outcome
        # that is not "ok" takes the same paths a pump coder error would.
        story_model = model

        async def headless_round(prompt: str) -> None:
            """One headless CODE round: attach the tool-neutral rules to the
            runner-built CODE REQUEST, run the child, map the outcome onto
            the runner's existing finish paths."""
            # a conflict or fix round that crashes parks at the human gate
            # (its caller's WorkspaceError path); only a code round fails
            # the story as headless_crash
            side_round = prompt.startswith(
                ("=== MERGE CONFLICT RESOLUTION REQUEST ===", "=== FIX REQUEST ===")
            )
            settings_now = load_settings(self.engine)
            test_timeout = float(
                settings_now.get("headless_test_timeout_seconds")
                or headless_exec.HEADLESS_TEST_TIMEOUT_DEFAULT
            )
            prompt = headless_exec.with_rules(
                prompt,
                test_command=test_command or None,
                verify_command=verify_command or None,
                test_timeout_seconds=test_timeout,
            )
            base_url: str | None = None
            api_key: str | None = None
            small_fast: str | None = None
            limit_reset_tz = "UTC"
            oauth = False
            try:
                resolved = self.registry.resolve(story_model or "")
                oauth = resolved.provider.kind == "claude_code"
                base_url = None if oauth else resolved.provider.base_url
                api_key = self.registry.effective_key(resolved.provider)
                small_fast = self._flash_model_for_provider(resolved)
                # the provider states usage-limit reset times in its own zone
                # (z.ai: UTC+8) — the headless stream parser must read them
                # in that zone, never as UTC
                limit_reset_tz = limit_reset_zone(resolved.provider)
            except UnknownModelError:
                base_url = None
                api_key = None
            config = headless_exec.HeadlessConfig(
                base_url=base_url,
                api_key=api_key,
                model=story_model or "",
                small_fast_model=small_fast,
                max_turns=story_max_turns
                or int(settings_now.get("tools_max_calls", 40) or 40),
                timeout_seconds=float(
                    settings_now.get(
                        "headless_timeout_seconds",
                        headless_exec.HEADLESS_TIMEOUT_DEFAULT,
                    )
                    or headless_exec.HEADLESS_TIMEOUT_DEFAULT
                ),
                test_timeout_seconds=test_timeout,
                # per-story artifact dir (kept transcripts land under
                # <data>/headless/<story>/<stamp>.jsonl)
                artifacts_dir=str(data_dir_for_artifacts()),
                limit_reset_tz=limit_reset_tz,
                oauth=oauth,
                effort=(settings_now.get("code_effort") or None) if oauth else None,
                add_dirs=(str(refs_dir),) if refs_dir else (),
            )
            # run_code_stage relays child stream events, but a quiet child
            # past WATCHDOG_TIMEOUT would still read as hung; the read loop
            # carries its own bound (headless_timeout_seconds), so floor the
            # watchdog with it for the duration of the CODE stage.
            def on_stream(payload: dict[str, Any]) -> None:
                publish_activity(
                    self.engine,
                    story_id,
                    "headless_stream",
                    {**payload, "phase": "coder", "executor": StoryExecution.HEADLESS},
                )

            session_pod: str | None = None  # pod of the last in-pod segment

            async def run_segment(
                seg_prompt: str, resume: tuple[str, str, bool] | None
            ) -> tuple[headless_exec.HeadlessOutcome, bool]:
                """One CLI run (a segment of the round) inside ONE model
                slot, tests it runs itself (targeted, cut at the short
                timeout) included. The pod is set up inside it
                (_coder_slot). `resume` = (session id, config dir, ran in
                the pod): the CLI session is resumed with `--resume`, unless
                its pod was replaced, which starts a fresh session.
                Returns the outcome and whether it ran in the pod."""
                nonlocal session_pod
                async with self._coder_slot(story_id):
                    # run_executor=pod: the CLI runs in the run's worker pod. A
                    # merge in progress (conflict resolution round) is redone
                    # in the pod from MERGE_HEAD (it is not in the bundle).
                    merge_head = await asyncio.to_thread(
                        workspaces.merge_head_sha, workspace_path
                    )
                    pod_ex = self._executors.get(story_id)
                    use_pod = bool(
                        pod_ex is not None
                        and pod_ex.mode == "pod"
                        and not pod_ex.disabled
                        and project_root
                    )
                    if (
                        resume is not None
                        and resume[2]
                        and use_pod
                        and getattr(pod_ex, "pod_name", None) != session_pod
                    ):
                        # the session died with its pod; the code is in the
                        # worktree
                        seg_prompt = f"{prompt}\n\n{seg_prompt}"
                        resume = None
                    pod_only = str(settings_now.get("run_executor") or "") == "pod"
                    if pod_only and not (use_pod and (resume is None or resume[2])):
                        if not project_root:
                            self._fail_infrastructure(
                                story_id, "run_executor=pod needs a project root for the coder"
                            )
                            raise _HeadlessAborted()
                        self._wait_for_pod(story_id)
                        raise _HeadlessRequeued()
                    if resume is not None:
                        # the session lives where the first segment ran
                        if resume[2] and not use_pod:
                            return (
                                headless_exec.HeadlessOutcome(
                                    outcome="fix",
                                    reason="worker pod unavailable for the session resume",
                                ),
                                False,
                            )
                        use_pod = resume[2]
                    # a resumed session keeps the MCP config it started with
                    graph_on = (
                        self._code_graph_project(story_id)[1]
                        if resume is None
                        else config.mcp_config is not None
                    )
                    if resume is not None:
                        if graph_on and not use_pod:
                            # cleaned up after each segment; the config stays
                            await self._graph_mcp(story_id, workspace_path, rebuild=True)
                    elif graph_on:
                        # the pod builds its own graph under /tmp; locally the
                        # graph lives in the data dir. Never in the worktree.
                        config.mcp_config = (
                            code_graph.pod_mcp_config_json(pods.REPO_DIR)
                            if use_pod
                            else await self._graph_mcp(story_id, workspace_path)
                        )
                    floor = config.timeout_seconds + (
                        pods.EXEC_MARGIN + 300.0 if use_pod else 0.0
                    )
                    self._set_watchdog_floor(story_id, floor)
                    try:
                        outcome: headless_exec.HeadlessOutcome | None = None
                        if use_pod:
                            assert pod_ex is not None
                            pod_ex.refs_dir = refs_dir
                            pod_ex.target_branch = target
                            try:
                                outcome = await asyncio.to_thread(
                                    pod_ex.run_headless,
                                    self._refs_for_pod(story_id, seg_prompt),
                                    config,
                                    on_stream,
                                    workspace=workspace_path,
                                    project_root=project_root,
                                    commit_message=f"story {story_id}: coder output",
                                    on_artefacts=_artefact_note_writer(self, story_id),
                                    base_ref=_story_base_ref(self, story_id),
                                    **({"merge_head": merge_head} if merge_head else {}),
                                    **(
                                        {"resume": (resume[0], resume[1])}
                                        if resume is not None
                                        else {}
                                    ),
                                )
                            except pods.FallbackCapFull as e:
                                self._requeue_fallback_wait(
                                    story_id, 0, note=getattr(e, "note", None)
                                )
                                raise _HeadlessRequeued() from None
                            except pods.PodUnavailable as e:
                                if pod_only:
                                    self._wait_for_pod(story_id, str(e))
                                    raise _HeadlessRequeued() from None
                                if resume is not None:
                                    return (
                                        headless_exec.HeadlessOutcome(
                                            outcome="fix",
                                            reason="worker pod unavailable for the session resume",
                                        ),
                                        True,
                                    )
                                if pods.local_fallback_disabled(pod_ex.settings):
                                    self._requeue_fallback_wait(story_id, 0)
                                    raise _HeadlessRequeued() from None
                                outcome = None  # before the exec started: run locally
                                if graph_on:
                                    config.mcp_config = await self._graph_mcp(
                                        story_id, workspace_path
                                    )
                            except pods.PodWorkLost as e:
                                self._report_side_work(story_id, pod_ex, secrets)
                                if self._still_this_run(story_id, pod_ex):
                                    self._stop_on_lost_work(story_id, e, secrets)
                                raise _HeadlessAborted() from None
                            except pods.PodRunLost as e:
                                # after it started: never rerun the round locally.
                                # The first loss requeues the story, a second
                                # fails it. After a cancel the endpoint marks the
                                # story failed itself, so only abort.
                                what = (
                                    "commit/pull-back failed"
                                    if isinstance(e, pods.PodCommitFailed)
                                    else "worker pod lost mid-run"
                                )
                                if self._requeue_pod_lost(story_id, str(e), pod_ex, what=what):
                                    raise _HeadlessRequeued() from None
                                if self._still_this_run(story_id, pod_ex):
                                    self._fail_infrastructure(story_id, f"{what}: {e}")
                                raise _HeadlessAborted() from None
                            session_pod = getattr(pod_ex, "pod_name", None)
                        if outcome is None:
                            resume_kwargs: dict[str, Any] = (
                                {
                                    "resume_session_id": resume[0],
                                    "config_dir": resume[1],
                                }
                                if resume is not None
                                else {}
                            )
                            use_pod = False
                            outcome = await asyncio.to_thread(
                                headless_exec.run_code_stage,
                                story_id=story_id,
                                worktree=workspace_path,
                                prompt=seg_prompt,
                                config=config,
                                on_event=on_stream,
                                **resume_kwargs,
                            )
                        return outcome, use_pod
                    finally:
                        self._clear_watchdog_floor(story_id)
                        if graph_on:
                            code_graph.cleanup(story_id)

            def check_cancelled(pod_mode: bool) -> None:
                pod_ex = self._executors.get(story_id)
                if story_id not in self._running or (
                    pod_ex is not None
                    and pod_mode
                    and not self._still_this_run(story_id, pod_ex)
                ):
                    raise _HeadlessAborted()

            async def run_suite(
                pod_mode: bool, unchanged_rerun: bool
            ) -> tuple[int, str, list[str], int]:
                """The full verify command outside the session: the model
                slot is already released, a test slot is held instead."""
                check_cancelled(pod_mode)
                pod_ex = self._executors.get(story_id)
                async with self._test_slot(
                    story_id, executor=pod_ex if pod_mode else None
                ):
                    self._set_watchdog_floor(story_id, verify_timeout)
                    try:
                        # hashed first: files the suite writes stay out of it
                        suite_tree = await self._suite_tree(workspace_path)
                        rc, output = await asyncio.to_thread(
                            _run_verify_command,
                            workspace_path,
                            verify_command,
                            verify_timeout,
                            project_root,
                            story_id,
                            pod_ex if pod_mode else None,
                            allow_local=not self._pod_mode(),
                        )
                    except pods.FallbackCapFull as e:
                        self._requeue_verify_wait(story_id, e)
                        raise _HeadlessRequeued() from None
                    finally:
                        self._clear_watchdog_floor(story_id)
                counts = parse_summaries(output)
                mismatch = count_mismatch(rc, counts)
                passed = rc == 0 and not mismatch
                ids, omitted = ([], 0) if passed else failed_tests(output)
                ids = [headless_exec._redact(i, secrets) for i in ids]
                self._store_verify_result(
                    story_id,
                    {
                        "passed": passed,
                        "command": verify_command,
                        "exit_code": rc,
                        "output": headless_exec._redact(trim_output(output), secrets),
                        "counts": counts,
                        "mismatch": mismatch,
                        "failed_tests": ids,
                        "failed_tests_omitted": omitted,
                        "suite_tree": suite_tree,
                        "ran_at": as_utc_iso(utcnow()),
                        **({"unchanged_rerun": True} if unchanged_rerun else {}),
                    },
                )
                return rc, output, ids, omitted

            def test_result_prompt(
                command: str, rc: int, output: str, ids: list[str], omitted: int,
                closing: str,
            ) -> str:
                block = failed_tests_block(ids, omitted)
                return (
                    "=== TEST RESULT ===\n"
                    + (f"{block}\n" if block else "")
                    + f"Command: {command}\n"
                    f"Exit code: {rc}\n"
                    "Output (tail):\n"
                    + output[-HEADLESS_TEST_RESULT_CAP:]
                    + f"\n\n{closing}"
                )

            async def tree_hash() -> str | None:
                # not _suite_tree: that is None during a pending merge
                try:
                    return await asyncio.to_thread(
                        workspaces.working_tree_hash, workspace_path
                    )
                except (workspaces.WorkspaceError, OSError):
                    return None

            secrets = headless_exec.run_secrets(config)
            if (pod_ex := self._executors.get(story_id)) is not None:
                pod_ex.side_work = {}
            first_tree: str | None = None
            last_tree: str | None = None
            segment_changed = False
            edited: dict[str, None] = {}
            requests = 0
            cuts = 0
            total_ms = 0
            total_turns: int | None = None
            total_usage: dict[str, Any] = {}
            resume: tuple[str, str, bool] | None = None
            resume_prompt = ""
            kept_local_dir: str | None = None
            try:
                while True:
                    before_tree = await tree_hash()
                    if resume is None:
                        first_tree = before_tree
                    outcome, in_pod = await run_segment(
                        prompt if resume is None else resume_prompt, resume
                    )
                    last_tree = await tree_hash()
                    segment_changed = segment_changed or before_tree != last_tree
                    edited.update(dict.fromkeys(outcome.edited_files))
                    kept_local_dir = None
                    total_ms += outcome.duration_ms or 0
                    if outcome.num_turns is not None:
                        total_turns = (total_turns or 0) + outcome.num_turns
                    for key, value in outcome.usage.items():
                        total_usage[key] = total_usage.get(key, 0) + value
                    cuts += outcome.targeted_cuts
                    for _ in range(outcome.targeted_cuts):
                        bus.publish(
                            "story_log",
                            {
                                "story_id": story_id,
                                "text": (
                                    "[coder:headless] targeted test run cut at "
                                    f"{config.test_timeout_seconds:.0f} s\n"
                                ),
                            },
                        )
                    if outcome.outcome != "run_tests":
                        break
                    if not in_pod:
                        kept_local_dir = outcome.config_dir
                    if not verify_command:
                        # no rule was sent: a stray marker is a plain finish
                        outcome.outcome = "ok"
                        break
                    if requests >= HEADLESS_MAX_TEST_REQUESTS:
                        bus.publish(
                            "story_log",
                            {
                                "story_id": story_id,
                                "text": (
                                    "[coder:headless] test request cap "
                                    f"({HEADLESS_MAX_TEST_REQUESTS}) reached; "
                                    "treating the round as finished\n"
                                ),
                            },
                        )
                        outcome.outcome = "ok"
                        break
                    requests += 1
                    assert outcome.session_id and outcome.config_dir
                    resume = (outcome.session_id, outcome.config_dir, in_pod)
                    prior = await self._unchanged_suite(
                        story_id, workspace_path, verify_command
                    )
                    # an unchanged red tree gets one more run: it may be a flaky test
                    if prior is not None and (
                        prior.get("passed") or prior.get("unchanged_rerun")
                    ):
                        check_cancelled(in_pod)
                        bus.publish(
                            "story_log",
                            {
                                "story_id": story_id,
                                "text": (
                                    "[coder:headless] tree unchanged since the suite "
                                    f"of {prior['ran_at']}; not run again\n"
                                ),
                            },
                        )
                        resume_prompt = test_result_prompt(
                            prior["command"],
                            prior["exit_code"],
                            prior["output"],
                            prior["failed_tests"],
                            prior["failed_tests_omitted"],
                            f"Nothing changed since this run of {prior['ran_at']}, so "
                            "it was not run again. End your turn without "
                            f"{headless_exec.RUN_TESTS_MARKER} when the work is done.",
                        )
                        continue
                    # a restart during the suite finds the code finished
                    if not side_round:
                        self._pod_note(story_id, "coder_suite_wait", {"feedback": False})
                    rc, suite_output, ids, omitted = await run_suite(
                        in_pod, prior is not None
                    )
                    if not side_round:
                        self._pod_note(story_id, "coder_suite_result", {"feedback": False})
                    resume_prompt = test_result_prompt(
                        verify_command,
                        rc,
                        headless_exec._redact(suite_output, secrets),
                        ids,
                        omitted,
                        "Continue the story. End your turn with "
                        f"{headless_exec.RUN_TESTS_MARKER} as the last line "
                        "to run the suite again.",
                    )
            finally:
                if kept_local_dir:
                    shutil.rmtree(kept_local_dir, ignore_errors=True)
                self._report_side_work(story_id, self._executors.get(story_id), secrets)
            if (
                edited
                and first_tree is not None
                and last_tree is not None
                and (first_tree == last_tree or not segment_changed)
            ):
                body = redact_secrets(
                    "The coder edited files, but the round ended with no change:\n"
                    + "\n".join(f"- {p}" for p in edited)
                )[:8192]
                with session_scope(self.engine) as db:
                    db.add(StoryNote(story_id=story_id, body=body, author="fubala"))
                    record_event(
                        db,
                        story_id,
                        "note",
                        {
                            "coder_round_no_change": True,
                            "files": list(edited),
                            "feedback": False,
                        },
                    )
            outcome.duration_ms = total_ms
            outcome.num_turns = total_turns
            outcome.usage = total_usage
            outcome.targeted_cuts = cuts
            with session_scope(self.engine) as db:
                record_event(
                    db,
                    story_id,
                    "note",
                    {
                        "executor": StoryExecution.HEADLESS,
                        "model": story_model,
                        "effort": config.effort,
                        "code_stage_ms": outcome.duration_ms or 0,
                        "num_turns": outcome.num_turns,
                        "outcome": outcome.outcome,
                        "exit_code": outcome.exit_code,
                        "graph_tool_calls": outcome.graph_tool_calls,
                        "test_requests": requests,
                        "targeted_cuts": cuts,
                        "feedback": False,
                    },
                )
                if outcome.synthetic_raw:
                    # the raw stdout lines of the CLI-generated events
                    record_event(
                        db,
                        story_id,
                        "note",
                        {
                            "headless_synthetic_raw": True,
                            "lines": outcome.synthetic_raw,
                            "feedback": False,
                        },
                    )
            publish_activity(
                self.engine,
                story_id,
                "round",
                {
                    "phase": "coder",
                    "executor": StoryExecution.HEADLESS,
                    "num_turns": outcome.num_turns,
                    "duration_ms": outcome.duration_ms,
                    "outcome": outcome.outcome,
                },
            )
            bus.publish(
                "story_log",
                {
                    "story_id": story_id,
                    "text": (
                        f"[coder:headless] {outcome.outcome}"
                        + (f" — {outcome.reason}" if outcome.reason else "")
                        + "\n"
                    ),
                },
            )
            if outcome.outcome not in ("ok", "run_tests"):
                # keep the round's work before the outcome ends the run
                if project_root:
                    try:
                        if not await asyncio.to_thread(
                            workspaces.merge_in_progress, workspace_path
                        ):
                            await asyncio.to_thread(
                                workspaces.commit,
                                project_root,
                                story_id,
                                f"story {story_id}: coder output",
                                _artefact_note_writer(self, story_id),
                                base_ref=_story_base_ref(self, story_id),
                            )
                    except workspaces.WorkspaceError as e:
                        log.warning("story %s: failed round not committed: %s", story_id, e)
                    await self._push_round(story_id)
            if outcome.outcome == "infra":
                # CLI authentication failure: infrastructure, not coder
                # feedback; the story keeps its model (as on the pump path)
                self._fail_infrastructure(
                    story_id, outcome.reason or "auth failure (headless)"
                )
                raise _HeadlessAborted()
            if outcome.outcome == "transient":
                # 429/usage limit from the CLI: patient requeue, never a fix
                # round (a rate limit is not coder feedback). A usage-limit
                # answer with a stated reset also HOLDS the provider, so
                # sibling stories on it wait for the window instead of each
                # burning a run into the same wall.
                if outcome.transient_kind == "unrecognized_model":
                    if self._handle_unrecognized_model(
                        story_id, story_model or "", outcome.reason or ""
                    ):
                        raise _LimitRequeued()
                    raise _HeadlessAborted()
                reason = outcome.reason or "rate limit (headless)"
                provider_id = (
                    story_model.split("/", 1)[0]
                    if story_model and "/" in story_model
                    else ""
                )
                kind = outcome.transient_kind or "rate_limit"
                if provider_id and kind == "rate_limit":
                    # a one-model limit holds that model only, never the provider
                    model_ref = self._model_limit_ref(
                        story_id, f"{reason}\n{outcome.limit_note or ''}", story_model
                    )
                    hold_until = self.set_provider_hold(
                        model_ref or provider_id,
                        utcnow() + headless_exec.CLAUDE_LIMIT_DEFAULT_WAIT
                        if model_ref
                        else outcome.limit_reset_at,
                        reason,
                    )
                    if outcome.limit_note:
                        with session_scope(self.engine) as db:
                            record_event(
                                db,
                                story_id,
                                "note",
                                {
                                    "provider_limit": True,
                                    "provider_id": provider_id,
                                    **(
                                        {"model": model_ref.split("/", 1)[1]}
                                        if model_ref
                                        else {}
                                    ),
                                    "limit": outcome.limit_note,
                                    "reset_at": outcome.limit_reset_at.isoformat()
                                    if outcome.limit_reset_at
                                    else None,
                                    "held_until": hold_until.isoformat(),
                                    "reason": reason,
                                    "feedback": False,
                                },
                            )
                self._requeue_for_rate_limit(
                    story_id,
                    reason,
                    reason="rate limit" if kind == "rate_limit" else "transient error",
                    classification=kind,
                )
                raise _LimitRequeued()
            if outcome.outcome == "fail":
                assert outcome.fail is not None
                self._fail_deliberate(
                    story_id, "coder", StoryExecution.HEADLESS, outcome.fail,
                    int(sum(total_usage.get(k, 0) for k in headless_exec.TOKEN_KEYS)),
                )
                raise _DeliberateFailStop()
            if outcome.fail_kind == "headless_crash" and not side_round:
                reason = outcome.reason or "headless coder failed"
                if story_model:
                    reason += f"; model {story_model}"
                with session_scope(self.engine) as db:
                    record_event(
                        db,
                        story_id,
                        "note",
                        {
                            "headless_crash": True,
                            "reason": reason,
                            "model": story_model or None,
                            "exit_code": outcome.exit_code,
                            "transcript_path": outcome.transcript_path,
                            "feedback": False,
                        },
                    )
                self._fail(story_id, reason, fail_kind="headless_crash")
                raise _HeadlessAborted()
            if outcome.outcome != "ok":
                if outcome.turn_cap and not side_round:
                    raise _TurnCapHit(outcome.reason or "headless coder failed")
                raise workspaces.WorkspaceError(
                    outcome.reason or "headless coder failed"
                )
            if outcome.transcript_path:
                # the kept, redacted session transcript: recorded in an
                # event and served read-only by GET /stories/{id}/headless-transcript
                with session_scope(self.engine) as db:
                    record_event(
                        db,
                        story_id,
                        "note",
                        {
                            "headless_transcript": True,
                            "path": outcome.transcript_path,
                            "feedback": False,
                        },
                    )
            if outcome.permission_denials:
                # BLOCKED TOOLS VISIBLE: a denied tool is never a silent ok.
                # A real StoryNote (the gate's work-log) plus an event, each
                # denial named with a short input summary.
                denial_lines = [
                    "headless: permission denied for "
                    f"{len(outcome.permission_denials)} tool call(s):"
                ]
                for d in outcome.permission_denials:
                    tool = d.get("tool", "?")
                    summary = d.get("input", "")
                    denial_lines.append(f"- {tool}: {summary}".rstrip())
                denial_body = redact_secrets("\n".join(denial_lines)).strip()
                with session_scope(self.engine) as db:
                    db.add(
                        StoryNote(
                            story_id=story_id,
                            body=denial_body[:8192],
                            author="fubala",
                        )
                    )
                    record_event(
                        db,
                        story_id,
                        "note",
                        {
                            "headless_denied_tools": True,
                            "denials": outcome.permission_denials,
                            "feedback": False,
                        },
                    )
                publish_activity(
                    self.engine,
                    story_id,
                    "round",
                    {
                        "phase": "coder",
                        "executor": StoryExecution.HEADLESS,
                        "num_turns": outcome.num_turns,
                        "duration_ms": outcome.duration_ms,
                        "outcome": outcome.outcome,
                        "permission_denials": len(outcome.permission_denials),
                    },
                )
                bus.publish(
                    "story_log",
                    {
                        "story_id": story_id,
                        "text": denial_body + "\n",
                    },
                )
            await self._memory_cited(story_id, "coder", outcome.summary)
            with session_scope(self.engine) as db:
                record_event(
                    db,
                    story_id,
                    "note",
                    {
                        "headless_result": True,
                        "num_turns": outcome.num_turns,
                        "duration_ms": outcome.duration_ms,
                        "usage": outcome.usage,
                        "result": outcome.summary or "",
                        "feedback": False,
                    },
                )
                row = db.get(Story, story_id)
                if row is not None:
                    row.coder_note = outcome.summary or ""
                    db.add(row)

        # every later coder round (merge-conflict resolution, reject retry,
        # verify fix) uses the SAME executor as the first one
        async def code_round(prompt: str) -> None:
            try:
                self._stop_if_held(story_id)
                await headless_round(prompt)
            except _LimitRequeued:
                await asyncio.to_thread(
                    self._undo_branch_moves, story_id, workspace_path, moved
                )
                raise
            moved.clear()
            self._undoable.pop(story_id, None)

        resumed_skip = False
        suite_skip = False
        turn_cap_reason: str | None = None
        turn_cap_verify: dict[str, Any] | None = None
        if await asyncio.to_thread(self._abort_merge, story_id, workspace_path):
            # a restart or requeue inside the take-in left a half-resolved
            # merge; committing it would stage markers. The pre-round take-in
            # below does it again on the clean branch.
            bus.publish(
                "story_log",
                {
                    "story_id": story_id,
                    "text": "[coder] aborted the interrupted merge; rerunning round 1\n",
                },
            )
        elif await asyncio.to_thread(self._is_resumed, story_id):
            turn_cap_reason = await asyncio.to_thread(self._resumed_turn_cap, story_id)
            if turn_cap_reason is None:
                resumed_skip = await asyncio.to_thread(
                    self._resumed_coder_round_done, story_id
                )
                if (
                    not resumed_skip
                    and project_root
                    and await asyncio.to_thread(self._resumed_suite_wait, story_id)
                ):
                    changes = await asyncio.to_thread(
                        workspaces.diff,
                        project_root,
                        story_id,
                        _story_base_ref(self, story_id),
                        max_chars=None,
                    )
                    suite_skip = bool(changes.strip())
        if turn_cap_reason is not None or resumed_skip or suite_skip:
            # no coder round, so no model slot: pass the gate here
            await self._gate_run(story_id)
        if turn_cap_reason is not None:
            bus.publish(
                "story_log",
                {
                    "story_id": story_id,
                    "text": "[coder] turn cap hit before the restart; verifying the branch\n",
                },
            )
            turn_cap_verify = await self._turn_cap_verify(
                story_id, project_root, workspace_path, turn_cap_reason
            )
        elif resumed_skip:
            bus.publish(
                "story_log",
                {
                    "story_id": story_id,
                    "text": "[coder] first round finished before the restart; kept\n",
                },
            )
        elif suite_skip:
            bus.publish(
                "story_log",
                {
                    "story_id": story_id,
                    "text": "[coder] code finished before the restart; kept\n",
                },
            )
        else:
            if (
                project_root
                and not created_new
                and await asyncio.to_thread(workspaces.behind_main, project_root, story_id)
            ):
                # a reused worktree whose branch lacks current main (land
                # conflict, main moved): take main in BEFORE the first round,
                # or the coder works on the old checkout and can never fix it.
                # The pod is made first (the run's first granted slot), so a
                # full quota requeues before the branch is committed or merged
                if pods.backend_node():
                    await self._gate_before_merge(story_id)
                await asyncio.to_thread(
                    workspaces.commit,
                    project_root,
                    story_id,
                    f"story {story_id}: coder output",
                    _artefact_note_writer(self, story_id),
                    base_ref=_story_base_ref(self, story_id),
                )
                await self._push_round(story_id)
                head_from = await asyncio.to_thread(workspaces.worktree_head, workspace_path)
                if not await take_in_main_and_resolve():
                    self._note_exec_return(story_id, "take-in-main unresolved")
                    return
                await asyncio.to_thread(
                    workspaces.commit,
                    project_root,
                    story_id,
                    _take_in_subject(story_id, target),
                    base_ref=_story_base_ref(self, story_id),
                )
                await self._push_round(story_id)
                new_base = await asyncio.to_thread(
                    workspaces._git,
                    workspaces._repo_root(project_root),
                    "merge-base",
                    f"fubala/{story_id}",
                    "HEAD",
                )
                new_base = new_base.strip()
                head_to = await asyncio.to_thread(workspaces.worktree_head, workspace_path)
                with session_scope(self.engine) as db:
                    story = db.get(Story, story_id)
                    old_base = story.base_ref if story else None
                    if story is not None:
                        story.base_ref = new_base
                        db.add(story)
                    record_event(
                        db,
                        story_id,
                        "note",
                        {
                            "phase": "pre-round-take-in",
                            "head_from": head_from,
                            "head_to": head_to,
                            "base_ref_from": old_base,
                            "base_ref_to": new_base,
                            "feedback": False,
                        },
                    )
            try:
                await code_round(user_prompt)
            except _TurnCapHit as e:
                # a rerun after a human reject must still prove new commits
                if code_reject_head:
                    raise
                with session_scope(self.engine) as db:
                    record_event(
                        db,
                        story_id,
                        "note",
                        {"kind": "coder_turn_cap", "reason": str(e), "feedback": False},
                    )
                turn_cap_verify = await self._turn_cap_verify(
                    story_id, project_root, workspace_path, str(e)
                )
        if project_root and not resumed_skip and turn_cap_verify is None:
            # commit BEFORE taking main in: an uncommitted coder change that
            # touches a file main also moved makes git refuse the merge
            # outright ("local changes would be overwritten"), which surfaces
            # as WorkspaceError — the story fails with no resolution round.
            # Committed, the same overlap becomes a normal merge conflict the
            # coder gets exactly one round to resolve.
            await asyncio.to_thread(
                workspaces.commit,
                project_root,
                story_id,
                f"story {story_id}: coder output",
                _artefact_note_writer(self, story_id),
                base_ref=_story_base_ref(self, story_id),
            )
            await self._push_round(story_id)
            if not await post_round_take_in():
                return
            bus.publish(
                "story_log", {"story_id": story_id, "text": "[coder] changes committed\n"}
            )
            head = await asyncio.to_thread(workspaces.worktree_head, workspace_path)
            with session_scope(self.engine) as db:
                record_event(db, story_id, "note", {"kind": "coder_round_done", "head": head})

        if code_reject_head:
            # The human rejected this code; a rerun that commits nothing must
            # never be reviewed as if the objection had been addressed. The
            # count is --first-parent --no-merges: main's own progress rides
            # in through the take-in MERGE commit (second parent), so only
            # commits landed directly on the story branch count as agent
            # work (AC4: main advancing is not coder work).
            new_commits = await asyncio.to_thread(
                workspaces.commits_since, project_root, story_id, code_reject_head
            )
            if new_commits == 0:
                bus.publish(
                    "story_log",
                    {
                        "story_id": story_id,
                        "text": (
                            "[coder] no new commits after the human reject — "
                            "one stronger retry\n"
                        ),
                    },
                )
                numbered = "\n".join(
                    f"{i}. {reason}" for i, reason in enumerate(reject_reasons, 1)
                )
                await code_round(
                    "\n".join(
                        [
                            "=== CODE REJECT RETRY ===",
                            f"# Story: {story_title}",
                            "",
                            "A human rejected the previous version of this code:",
                            numbered or "(no reason recorded)",
                            "",
                            "each item must change code or tests; a round "
                            "without a commit is rejected",
                        ]
                    )
                )
                await asyncio.to_thread(
                    workspaces.commit,
                    project_root,
                    story_id,
                    f"story {story_id}: coder output",
                    _artefact_note_writer(self, story_id),
                    base_ref=_story_base_ref(self, story_id),
                )
                await self._push_round(story_id)
                if project_root and not await post_round_take_in():
                    return
                recount = await asyncio.to_thread(
                    workspaces.commits_since, project_root, story_id, code_reject_head
                )
                if recount == 0:
                    # parks at the human gate with an explicit marker: never
                    # silently reviewed, never requeued (a requeue would loop
                    # the same no-op round forever)
                    with session_scope(self.engine) as db:
                        record_event(
                            db,
                            story_id,
                            "note",
                            {
                                "code_reject": True,
                                "gate": "code",
                                "no_op": True,
                                "by": "code-reviewer",
                            },
                        )
                    self._finish(
                        story_id,
                        StoryStatus.HUMAN_REVIEW,
                        StoryStatus.EXECUTING,
                        error="coder made no changes after the human reject",
                    )
                    self._note_exec_return(story_id, "no changes after human reject")
                    return
            with session_scope(self.engine) as db:
                story = db.get(Story, story_id)
                if story is not None and story.code_reject_head:
                    # proven reacted-to: drop the marker in the SAME session
                    # that finishes to AI_REVIEW, so a crash between the two
                    # cannot leave a consumed marker parked on a story
                    story.code_reject_head = None
                    story.updated_at = utcnow()
                    db.add(story)
                    record_event(
                        db, story_id, "note", {"code_reject_cleared": True}
                    )

        # vendored-dependency guard (16 Oct lesson): the coder must never reach
        # review with node_modules/site-packages/.venv dumps or mass file adds.
        # Diff against story.base_ref — never HEAD — because retries accumulate.
        violation = None
        offenses = 0
        if project_root:
            with Session(self.engine) as db:
                story_row = db.get(Story, story_id)
                base = story_row.base_ref if story_row else None
                events = db.exec(
                    select(StoryEvent)
                    .where(
                        StoryEvent.story_id == story_id,
                        StoryEvent.kind == "note",
                    )
                    .order_by(StoryEvent.id)
                ).all()
            for ev in events:
                try:
                    data = json.loads(ev.data or "{}")
                except ValueError:
                    continue
                if isinstance(data, dict) and data.get("by") == "vendored-guard":
                    offenses += 1
            diff_text = await asyncio.to_thread(
                workspaces.diff, project_root, story_id, base, max_chars=None
            )
            added_paths = workspaces.diff_added_paths(diff_text)
            violation = vendored_guard(added_paths)
        if violation:
            with session_scope(self.engine) as db:
                record_event(
                    db,
                    story_id,
                    "note",
                    {"reason": violation, "by": "vendored-guard"},
                )
            bus.publish(
                "story_log",
                {
                    "story_id": story_id,
                    "text": f"[vendored-guard] {violation.splitlines()[0][:300]}\n",
                },
            )
            if offenses == 0:
                # first offense: requeue to the coder so the reason lands in
                # prev_feedback on the retry (never silently discarded)
                self._finish(story_id, StoryStatus.QUEUED, StoryStatus.EXECUTING)
                self._note_exec_return(story_id, "vendored guard requeued")
                return
            # repeat offense: preserve the work with a visible marker — a
            # human decides, we never delete (the 16 Oct lesson)
            self._finish(
                story_id,
                StoryStatus.HUMAN_REVIEW,
                StoryStatus.EXECUTING,
                verify_result=json.dumps(
                    {
                        "passed": False,
                        "command": "vendored-guard",
                        "attempts": 0,
                        "exit_code": 1,
                        "output": violation[:4000],
                    }
                ),
            )
            self._note_exec_return(story_id, "vendored guard failed")
            return

        if turn_cap_verify is not None:
            # green turn-cap verify: no fix rounds, the review judges
            # completeness
            self._finish(
                story_id,
                StoryStatus.AI_REVIEW,
                StoryStatus.EXECUTING,
                verify_result=json.dumps(turn_cap_verify),
            )
            self._note_exec_return(story_id, "turn cap reached")
            return
        try:
            verify = await self._verify_and_fix(
                story_id,
                project_root,
                workspace_path,
                code_round,
                story_title,
                spec,
                park_on_round_crash=True,
            )
        except _FixRoundParked:
            self._note_exec_return(story_id, "fix round parked")
            return
        if verify and project_root and verify.get("tree"):
            # a base merge pending or landed after verify: the tree that
            # reaches the code gate must be the tree verify passed
            stale = await asyncio.to_thread(
                workspaces.merge_in_progress, workspace_path
            ) or (await self._worktree_tree(workspace_path)) != verify["tree"]
            if stale:
                try:
                    verify = await self._verify_and_fix(
                        story_id,
                        project_root,
                        workspace_path,
                        code_round,
                        story_title,
                        spec,
                        park_on_round_crash=True,
                    )
                except _FixRoundParked:
                    self._note_exec_return(story_id, "fix round parked")
                    return
                if (
                    not verify
                    or await asyncio.to_thread(workspaces.merge_in_progress, workspace_path)
                    or (await self._worktree_tree(workspace_path)) != verify.get("tree")
                ):
                    self._finish(
                        story_id,
                        StoryStatus.HUMAN_REVIEW,
                        StoryStatus.EXECUTING,
                        error="tree changed after verify",
                        verify_result=json.dumps(verify) if verify else None,
                    )
                    self._note_exec_return(story_id, "tree changed after verify")
                    return
        self._finish(
            story_id,
            StoryStatus.AI_REVIEW,
            StoryStatus.EXECUTING,
            verify_result=json.dumps(verify) if verify else None,
        )

    def _store_verify_result(
        self, story_id: str, result: dict[str, Any], db: Session | None = None
    ) -> None:
        """Store a finished verify on the story right away. No status guard:
        `_finish` skips silently once the status moved on, and a story that
        ran a verify must never reach human_review with verify_result null."""
        if db is None:
            with session_scope(self.engine) as own:
                self._store_verify_result(story_id, result, own)
            return
        story = db.get(Story, story_id)
        if story is None:
            return
        story.verify_result = json.dumps(result)
        story.updated_at = utcnow()
        db.add(story)

    def _verify_baseline_flag(
        self,
        story_id: str,
        command: str,
        ran: int,
        threshold_pct: float,
        project_root: str,
    ) -> dict[str, Any] | None:
        """Flag a clear drop in tests run against the newest green DONE story
        of the same project, with the same target branch (`main` when the
        story has none) and the same verify command. Advisory: never changes
        `passed`. No baseline story = nothing flagged. A command with the
        `--affected` flag runs a selection, so it is never compared."""
        if re.search(r"""(?<![^\s'"])--affected(?![^\s'"=;&|()<>])""", command):
            return None
        with Session(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None:
                return None
            cond = (
                Story.project_id == story.project_id
                if story.project_id is not None
                else Story.project_id.is_(None)  # type: ignore[union-attr]
            )
            rows = db.exec(
                select(Story)
                .where(
                    cond,
                    Story.status == StoryStatus.DONE,
                    Story.id != story_id,
                    Story.verify_result.is_not(None),  # type: ignore[union-attr]
                )
                .order_by(Story.updated_at.desc())  # type: ignore[attr-defined]
            ).all()
            base_ref = story.base_ref
            story_target = story_target_branch(db, story)
            targets = epic_targets(db)
            baseline_ran = None
            for row in rows:
                if targets.get(row.epic_id) != story_target:
                    continue
                try:
                    vr = json.loads(row.verify_result or "")
                except ValueError:
                    continue
                if not isinstance(vr, dict) or not vr.get("passed"):
                    continue
                if vr.get("command") != command:
                    continue
                c = vr.get("counts")
                if isinstance(c, dict) and isinstance(c.get("ran"), int):
                    baseline_ran = c["ran"]
                    break
        if baseline_ran is None:
            return None
        delta = 0
        try:
            diff_text = workspaces.diff(
                project_root, story_id, base_ref, max_chars=None
            )
        except Exception:  # noqa: BLE001 - advisory only
            diff_text = ""
        for line in diff_text.splitlines():
            if line.startswith(("+++", "---")):
                continue
            if re.match(r"[+-]\s*(?:async\s+)?def test_", line):
                delta += 1 if line[0] == "+" else -1
        expected = baseline_ran + delta
        if ran < expected * (1 - threshold_pct / 100):
            return {
                "main_ran": baseline_ran,
                "flag": f"ran {ran} tests, {story_target or 'main'} ran {baseline_ran}",
            }
        return None

    def _resumed_this_stage(self, story_id: str) -> bool:
        """True when this stage run is a restart resume: a resumed_after_restart
        note sits newer than the last real status change (the boundary used by
        _resumed_coder_round_done)."""
        if story_id not in self._resumed:
            return False
        with Session(self.engine) as db:
            rows = db.exec(
                select(StoryEvent)
                .where(
                    StoryEvent.story_id == story_id,
                    StoryEvent.kind.in_(["status", "note"]),
                )
                .order_by(StoryEvent.id.desc())
            ).all()
        for row in rows:
            try:
                data = json.loads(row.data)
            except ValueError:
                data = None
            if not isinstance(data, dict):
                data = {}
            if row.kind == "note":
                if data.get("kind") == "resumed_after_restart":
                    return True
            elif "from" not in data or "to" not in data or data["from"] != data["to"]:
                return False
        return False

    async def _resumed_code_section(
        self, story_id: str, workspace_path: Path, headless: bool
    ) -> str:
        """The code-stage '## Resumed after restart' section: diff stat against
        base_ref and, for headless, the newest kept transcript's tail."""
        base_ref = _story_base_ref(self, story_id)
        try:
            diff_stat = await asyncio.to_thread(
                workspaces._git,
                workspace_path,
                "diff",
                "--stat",
                *([base_ref] if base_ref else []),
            )
            diff_stat = diff_stat[-4000:]
        except Exception as e:  # noqa: BLE001 - never fail the round on this
            diff_stat = f"diff stat unavailable: {e}"
        transcript: str | None = None
        if headless:
            directory = (
                data_dir_for_artifacts() / "headless" / headless_exec._safe(story_id)
            )
            try:
                newest = sorted(directory.glob("*.jsonl"), key=lambda f: f.name)
                if newest:
                    transcript = newest[-1].read_text(
                        encoding="utf-8", errors="replace"
                    )[-4000:]
            except OSError:
                transcript = None
        return _resumed_section(diff_stat, transcript, headless)

    @staticmethod
    def _stage_events(rows: list[StoryEvent]) -> list[tuple[StoryEvent, dict[str, Any]]]:
        """(row, data) of `rows` (oldest first), returned newest first, without
        the status events of a cap put-back, which ends no stage: an
        executing -> queued with fallback_cap_wait and the queued -> executing
        that follows it."""
        out: list[tuple[StoryEvent, dict[str, Any]]] = []
        put_back = False
        for row in rows:
            try:
                data = json.loads(row.data)
            except ValueError:
                data = None
            if not isinstance(data, dict):
                data = {}
            if row.kind == "status":
                move = (data.get("from"), data.get("to"))
                if move == (StoryStatus.EXECUTING, StoryStatus.QUEUED) and data.get(
                    "fallback_cap_wait"
                ):
                    put_back = True
                    continue
                if put_back and move[0] != move[1]:
                    put_back = False
                    if move == (StoryStatus.QUEUED, StoryStatus.EXECUTING):
                        continue
            out.append((row, data))
        out.reverse()
        return out

    def _is_resumed(self, story_id: str) -> bool:
        """Picked up as a restart orphan, or still holding its restart turn
        (a put-back drops the story from `_resumed`)."""
        if story_id in self._resumed:
            return True
        with Session(self.engine) as db:
            story = db.get(Story, story_id)
            return story is not None and story.resumed_turn is not None

    def _stage_since_boundary(
        self, db: Session, story_id: str
    ) -> tuple[list[dict[str, Any]], datetime | None]:
        """The note data dicts newer than the stage boundary (newest first)
        and the boundary's created_at (None if there is none). The boundary
        is the newest status event with from != to (orphan pickups record
        from == to), cap put-backs aside (`_stage_events`)."""
        notes: list[dict[str, Any]] = []
        rows = db.exec(
            select(StoryEvent)
            .where(
                StoryEvent.story_id == story_id,
                StoryEvent.kind.in_(["status", "note"]),
            )
            .order_by(StoryEvent.id)
        ).all()
        for row, data in self._stage_events(rows):
            if row.kind == "note":
                notes.append(data)
            elif "from" not in data or "to" not in data or data["from"] != data["to"]:
                return notes, row.created_at
        return notes, None

    def _resumed_coder_round_done(self, story_id: str) -> bool:
        """True when the interrupted run of this stage finished and committed
        its first coder round; same stage boundary as _resumed_verify_attempts."""
        if not self._is_resumed(story_id):
            return False
        with Session(self.engine) as db:
            notes, _ = self._stage_since_boundary(db, story_id)
        return any(n.get("kind") == "coder_round_done" for n in notes)

    def _resumed_suite_wait(self, story_id: str) -> bool:
        """True when the interrupted coder round of this stage had ended its
        work and waited for the suite: no coder_round_done, and the newest
        suite note is coder_suite_wait."""
        if not self._is_resumed(story_id):
            return False
        with Session(self.engine) as db:
            notes, _ = self._stage_since_boundary(db, story_id)
        kinds = [n.get("kind") for n in notes]
        if "coder_round_done" in kinds:
            return False
        suite = [k for k in kinds if k in ("coder_suite_wait", "coder_suite_result")]
        return suite[:1] == ["coder_suite_wait"]

    def _resumed_turn_cap(self, story_id: str) -> str | None:
        """The reason of the coder_turn_cap note the interrupted run of this
        stage recorded, or None; same stage boundary as
        _resumed_coder_round_done."""
        if not self._is_resumed(story_id):
            return None
        with Session(self.engine) as db:
            notes, _ = self._stage_since_boundary(db, story_id)
        for n in notes:
            if n.get("kind") == "coder_turn_cap":
                return str(n.get("reason") or "headless coder failed")
        return None

    async def _turn_cap_verify(
        self, story_id: str, project_root: str, workspace_path: Path, reason: str
    ) -> dict[str, Any]:
        """The first coder round stopped on the turn cap: run the verify
        command once on the branch as it stands. Returns the green result;
        an empty diff, no verify command or a red verify raise _TurnCapHit,
        which parks a story with unmerged work under the "failed with unmerged
        work: " prefix and otherwise fails it with the bare reason. Every step is
        idempotent: a restart replays it from the coder_turn_cap note."""
        await asyncio.to_thread(
            workspaces.commit,
            project_root,
            story_id,
            f"story {story_id}: coder output",
            _artefact_note_writer(self, story_id),
            base_ref=_story_base_ref(self, story_id),
        )
        await self._push_round(story_id)
        diff_text = await asyncio.to_thread(
            workspaces.diff,
            project_root,
            story_id,
            _story_base_ref(self, story_id),
            max_chars=None,
        )
        if not diff_text.strip():
            raise _TurnCapHit(reason)
        with Session(self.engine) as db:
            story = db.get(Story, story_id)
            project_id = story.project_id if story is not None else None
            command, timeout = resolve_verify_command(db, project_id, story_id)
        if not command:
            raise _TurnCapHit(reason)
        async with self._test_slot(story_id, executor=self._executors.get(story_id)):
            self._set_watchdog_floor(story_id, timeout)
            try:
                rc, output = await asyncio.to_thread(
                    _run_verify_command,
                    workspace_path,
                    command,
                    timeout,
                    project_root,
                    story_id,
                    self._executors.get(story_id),
                    allow_local=not self._pod_mode(),
                )
            except pods.FallbackCapFull as e:
                self._requeue_verify_wait(story_id, e)
                raise _HeadlessRequeued() from None
            finally:
                self._clear_watchdog_floor(story_id)
        counts = parse_summaries(output)
        mismatch = count_mismatch(rc, counts)
        passed = rc == 0 and not mismatch
        ids, omitted = ([], 0) if passed else failed_tests(output)
        result = {
            "passed": passed,
            "command": command,
            "attempts": 1,
            "exit_code": rc,
            "output": redact_secrets(trim_output(output)),
            "counts": counts,
            "mismatch": mismatch,
            "failed_tests": [redact_secrets(i) for i in ids],
            "failed_tests_omitted": omitted,
            "tree": await self._worktree_tree(workspace_path),
        }
        bus.publish(
            "story_log",
            {
                "story_id": story_id,
                "text": f"[verify] turn cap: {'PASSED' if passed else f'FAILED (exit {rc})'}\n",
            },
        )
        self._store_verify_result(story_id, result)
        if not passed:
            raise _TurnCapHit(reason)
        with session_scope(self.engine) as db:
            # one note per run: the stage boundary is found by
            # _stage_since_boundary
            _, boundary = self._stage_since_boundary(db, story_id)
            existing = select(StoryNote).where(
                StoryNote.story_id == story_id,
                StoryNote.author == "fubala",
                StoryNote.body == TURN_CAP_NOTE,
            )
            if boundary is not None:
                existing = existing.where(StoryNote.created_at >= boundary)
            if db.exec(existing).first() is None:
                db.add(StoryNote(story_id=story_id, body=TURN_CAP_NOTE, author="fubala"))
        return result

    def _resumed_verify_attempts(self, story_id: str) -> int:
        """Verify rounds already spent by the interrupted run of this stage.
        0 unless the story was resumed after a restart; the stage boundary is
        that of _stage_since_boundary."""
        if not self._is_resumed(story_id):
            return 0
        with Session(self.engine) as db:
            rows = db.exec(
                select(StoryEvent)
                .where(
                    StoryEvent.story_id == story_id,
                    StoryEvent.kind.in_(["status", "verify"]),
                )
                .order_by(StoryEvent.id)
            ).all()
        for row, data in self._stage_events(rows):
            if row.kind == "verify":
                attempt = data.get("attempt")
                return attempt if isinstance(attempt, int) else 0
            if "from" not in data or "to" not in data or data["from"] != data["to"]:
                return 0
        return 0

    async def _worktree_tree(self, workspace_path: Path) -> str | None:
        try:
            return await asyncio.to_thread(workspaces.worktree_tree, workspace_path)
        except workspaces.WorkspaceError:
            return None

    async def _suite_tree(self, workspace_path: Path) -> str | None:
        """Working-tree hash for an in-round suite; None when it cannot vouch
        for anything (pending merge, no git workspace)."""
        try:
            if await asyncio.to_thread(workspaces.merge_in_progress, workspace_path):
                return None
            return await asyncio.to_thread(workspaces.working_tree_hash, workspace_path)
        except (workspaces.WorkspaceError, OSError):
            return None

    async def _reusable_suite(
        self, story_id: str, workspace_path: Path, command: str
    ) -> dict[str, Any] | None:
        """The stored in-round result when it is green and ran this command on
        exactly the current tree, else None."""
        with Session(self.engine) as db:
            story = db.get(Story, story_id)
            raw = story.verify_result if story is not None else None
        try:
            prior = json.loads(raw or "")
        except ValueError:
            return None
        if not (
            isinstance(prior, dict)
            and prior.get("passed") is True
            and prior.get("exit_code") == 0
            and not prior.get("mismatch")
            and prior.get("suite_tree")
            and prior.get("ran_at")
            and prior.get("command") == command
        ):
            return None
        if prior["suite_tree"] != await self._worktree_tree(workspace_path):
            return None
        if await asyncio.to_thread(workspaces.merge_in_progress, workspace_path):
            return None
        return prior

    async def _unchanged_suite(
        self, story_id: str, workspace_path: Path, command: str
    ) -> dict[str, Any] | None:
        """The stored in-round result, green or red, when it ran this command
        on exactly the current tree, else None."""
        with Session(self.engine) as db:
            story = db.get(Story, story_id)
            raw = story.verify_result if story is not None else None
        try:
            prior = json.loads(raw or "")
        except ValueError:
            return None
        if not (
            isinstance(prior, dict)
            and prior.get("suite_tree")
            and prior.get("ran_at")
            and prior.get("command") == command
        ):
            return None
        if prior["suite_tree"] != await self._suite_tree(workspace_path):
            return None
        return prior

    async def _verify_and_fix(
        self,
        story_id: str,
        project_root: str | None,
        workspace_path: Path,
        coder_round: Callable[[str], Awaitable[None]],
        title: str,
        spec: str | None,
        park_on_round_crash: bool = False,
    ) -> dict[str, Any] | None:
        """Run the verify command in the worktree; failures bounce back to the
        coder for bounded fix rounds. The result lands on the story (and gates
        the final merge). None = verification not configured."""
        settings = load_settings(self.engine)
        max_attempts = 1 + int(settings.get("verify_fix_rounds", 2))
        with Session(self.engine) as db:
            story = db.get(Story, story_id)
            project_id = story.project_id if story is not None else None
            # extracted helper: the coder's run_verify tool resolves the same
            # command through this exact function, so they cannot drift
            command, timeout = resolve_verify_command(db, project_id, story_id)
        if not command or not project_root:
            return None
        result: dict[str, Any] = {}
        attempts = await asyncio.to_thread(self._resumed_verify_attempts, story_id)
        while attempts < max_attempts:
            attempts += 1
            # verify runs on a committed tree (the conflict-marker guard sits
            # in commit()); the tree id is stored so later steps can prove
            # nothing changed after verify
            committed = False
            try:
                await asyncio.to_thread(
                    workspaces.commit,
                    project_root,
                    story_id,
                    f"story {story_id}: pre-verify",
                    _artefact_note_writer(self, story_id),
                    base_ref=_story_base_ref(self, story_id),
                )
                committed = True
                await self._push_round(story_id)
            except workspaces.ConflictMarkersRefused:
                raise
            except workspaces.WorkspaceError:
                pass  # no git workspace (bare verify): nothing to commit
            # a green in-round suite of this very tree stands in for this run, in
            # any attempt: the proof does not depend on the attempt number
            prior = None
            if committed:
                prior = await self._reusable_suite(story_id, workspace_path, command)
            if prior is None:
                # `_run_verify_command` stays sync (test_warm_verify.py pins its
                # rc 124/125 mapping, timeout kill, cwd/env and warm-verify
                # stamps); it runs in a thread so the loop keeps serving
                # /health, SSE and other stories during a long verify.
                # Verify emits NOTHING on the bus: without flooring the
                # watchdog, a healthy verify longer than WATCHDOG_TIMEOUT reads
                # as a hung stream and is killed mid-round. The verify carries
                # its own bound (`timeout`), so the floor is timeout + margin.
                # One test slot for the whole run (in-process or in the worker
                # pod), and no model slot: the story asks for one again only for
                # a fix round, queueing behind everyone already waiting.
                await self._wait_for_train_ci(story_id)
                async with self._test_slot(
                    story_id, executor=self._executors.get(story_id)
                ):
                    self._set_watchdog_floor(story_id, timeout)
                    try:
                        rc, output = await asyncio.to_thread(
                            _run_verify_command,
                            workspace_path,
                            command,
                            timeout,
                            project_root,
                            story_id,
                            self._executors.get(story_id),
                            allow_local=not self._pod_mode(),
                        )
                    except pods.FallbackCapFull as e:
                        self._requeue_verify_wait(story_id, e)
                        raise _HeadlessRequeued() from None
                    finally:
                        self._clear_watchdog_floor(story_id)
                counts = parse_summaries(output)
                mismatch = count_mismatch(rc, counts)
                tail = trim_output(output)
            else:
                rc = 0
                output = tail = prior.get("output") or ""
                counts, mismatch = prior.get("counts"), prior.get("mismatch")
                bus.publish(
                    "story_log",
                    {
                        "story_id": story_id,
                        "text": f"[verify] reused in-round suite of {prior['ran_at']}\n",
                    },
                )
            passed = rc == 0 and not mismatch
            ids, omitted = ([], 0) if passed else failed_tests(output)
            ids = [redact_secrets(i) for i in ids]
            result = {
                "passed": passed,
                "command": command,
                "attempts": attempts,
                "exit_code": rc,
                "output": tail,
                "counts": counts,
                "mismatch": mismatch,
                "failed_tests": ids,
                "failed_tests_omitted": omitted,
                "tree": await self._worktree_tree(workspace_path),
            }
            if prior is not None:
                base = await asyncio.to_thread(
                    workspaces.merge_base_with_target, project_root, story_id
                )
                result.update(reused=True, ran_at=prior["ran_at"], base=base)
            if passed and counts:
                baseline = await asyncio.to_thread(
                    self._verify_baseline_flag,
                    story_id,
                    command,
                    counts["ran"],
                    float(settings.get("verify_drop_threshold_pct", 2.0)),
                    project_root,
                )
                if baseline:
                    result["baseline"] = baseline
                    with session_scope(self.engine) as db:
                        record_event(
                            db,
                            story_id,
                            "note",
                            {
                                "phase": "verify",
                                "reason": baseline["flag"],
                                "feedback": False,
                            },
                        )
            totals = (counts or {}).get("totals") or {}
            count_text = (
                f" [{totals.get('passed', 0)} passed, {totals.get('failed', 0)} failed, "
                f"{totals.get('errors', 0)} errors, {totals.get('skipped', 0)} skipped]"
                if counts
                else ""
            )
            bus.publish(
                "story_log",
                {
                    "story_id": story_id,
                    "text": f"[verify] round {attempts}: "
                    f"{'PASSED' if passed else f'FAILED (exit {rc})'}"
                    f"{count_text}{f' - {mismatch}' if mismatch else ''}\n",
                },
            )
            with session_scope(self.engine) as db:
                record_event(
                    db,
                    story_id,
                    "verify",
                    {
                        "attempt": attempts,
                        "passed": passed,
                        "exit_code": rc,
                        "counts": totals if counts else None,
                        "mismatch": mismatch,
                        **({"reused": True, "base": base} if prior is not None else {}),
                    },
                )
                self._store_verify_result(story_id, result, db)
            if passed:
                break
            if attempts < max_attempts:
                bus.publish(
                    "story_log",
                    {"story_id": story_id, "text": "[verify] asking the coder to fix\n"},
                )
                block = failed_tests_block(ids, omitted)
                fix_prompt = "\n".join(
                    [
                        "=== FIX REQUEST ===",
                        f"# Story: {title}",
                        *([block] if block else []),
                        "## Spec to implement",
                        (spec or "")[:8000],
                        f"## Verification is failing (exit {rc}"
                        f"{f', {mismatch}' if mismatch else ''})",
                        f"$ {command}",
                        "```",
                        tail,
                        "```",
                        "Fix the code in the workspace so verification passes. "
                        "Prefer minimal, targeted changes.",
                    ]
                )
                try:
                    await coder_round(fix_prompt)
                except _HeadlessRequeued:
                    raise
                except (workspaces.WorkspaceError, GatewayError) as e:
                    if not park_on_round_crash or (
                        isinstance(e, GatewayError) and _is_transient_error(str(e))
                    ):
                        raise
                    msg = redact_secrets(str(e))
                    with session_scope(self.engine) as db:
                        record_event(
                            db,
                            story_id,
                            "note",
                            {
                                "phase": "verify-fix",
                                "fix_round_error": msg,
                                "attempt": attempts,
                                "feedback": False,
                            },
                        )
                    bus.publish(
                        "story_log",
                        {
                            "story_id": story_id,
                            "text": f"[verify] fix round failed: {msg}\n",
                        },
                    )
                    self._finish(
                        story_id,
                        StoryStatus.HUMAN_REVIEW,
                        StoryStatus.EXECUTING,
                        error=f"verify fix round {attempts} failed: {msg}",
                        verify_result=json.dumps(result),
                    )
                    raise _FixRoundParked() from e
                await asyncio.to_thread(
                    workspaces.commit,
                    project_root,
                    story_id,
                    f"story {story_id}: fix round {attempts}",
                    _artefact_note_writer(self, story_id),
                    base_ref=_story_base_ref(self, story_id),
                )
                await self._push_round(story_id)
        return result

    async def _impact_section(
        self, story_id: str, project_root: str, base: str, settings: dict
    ) -> str:
        """The `## Impact report` prompt section for a story diff, recorded
        as a note event. Fails open: the section then says it is unavailable.
        In the cluster the graph is built and read in the story's worker pod."""
        worktree = workspaces.worktree_path(project_root, story_id)
        report: str | None = None
        if self._review_local_forbidden(settings):
            await self._ensure_review_pod(story_id, settings)
            executor = self._executors[story_id]
            command = code_graph.pod_impact_command(pods.REPO_DIR, base)

            def pod_report() -> str | None:
                executor.sync_workspace(worktree)
                rc, out = executor.run(
                    command, "", None, code_graph.REPORT_TIMEOUT + code_graph.POD_BUILD_TIMEOUT
                )
                return code_graph.parse_pod_impact(out, pods.REPO_DIR) if rc == 0 else None

            try:
                report = await asyncio.to_thread(pod_report)
            except pods.FallbackCapFull as e:
                self._requeue_fallback_wait(
                    story_id, pods.fallback_cap(settings), note=getattr(e, "note", None)
                )
                raise _HeadlessRequeued() from None
            except pods.PodUnavailable:
                self._review_pod_unavailable(
                    story_id, executor, "the impact report could not start"
                )
        else:
            out_dir = code_graph.graph_dir(story_id)
            try:
                built = await asyncio.to_thread(code_graph.build, worktree, out_dir)
                if built is not None:
                    report = await asyncio.to_thread(
                        code_graph.impact_report, worktree, base, built
                    )
            finally:
                code_graph.cleanup(story_id)
        with session_scope(self.engine) as db:
            record_event(
                db,
                story_id,
                "note",
                {
                    "impact_report": True,
                    "content": report or code_graph.UNAVAILABLE,
                    "available": report is not None,
                    "feedback": False,
                },
            )
        return code_graph.report_section(report)

    async def _run_code_review(self, story_id: str) -> None:
        settings = load_settings(self.engine)
        project_root = settings.get("project_root")
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None or story.status != StoryStatus.AI_REVIEW or not story.base_ref:
                return
            project_id = story.project_id
            base = story.base_ref
        # no session across the git awaits below (pool exhaustion, 12 Nov).
        # The worktree lives in the STORY'S project (created there by
        # `_execute_story`), not necessarily the global project_root —
        # diffing the wrong repo reads as "no changes" and fails the
        # story. Same resolution pattern as `_generate_spec`.
        proj_root, _, _ = self._project_roots(project_id)
        project_root = proj_root or project_root
        diff = (
            # git diff over a big repo is loop-blocking slow: run it in a
            # thread (see test_event_loop_responsiveness.py)
            await asyncio.to_thread(
                workspaces.diff, project_root, story_id, base, max_chars=None
            )
            if project_root
            else ""
        )
        # off-branch detection (advisory gate): a coder that left the
        # worktree on another branch (ext/*, the empty-land incident)
        # has commits the story branch will not carry — the diff above
        # still shows them because it reads the worktree FILES. Flag it
        # for the reviewer; no auto-fix anywhere (push adopts the
        # worktree HEAD itself at approve time).
        head_ref = (
            await asyncio.to_thread(workspaces.head_branch, project_root, story_id)
            if project_root and diff.strip()
            else ""
        )
        head_sha_now = ""
        if head_ref and head_ref != f"fubala/{story_id}":
            try:
                head_sha_now = (
                    await asyncio.to_thread(
                        workspaces._git,
                        workspaces.worktree_path(project_root, story_id),
                        "rev-parse",
                        "HEAD",
                    )
                ).strip()
            except workspaces.WorkspaceError:
                pass
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None:
                return
            if not diff.strip():
                no_change_notes = [
                    e
                    for e in db.exec(
                        select(StoryEvent).where(
                            StoryEvent.story_id == story_id, StoryEvent.kind == "note"
                        )
                    ).all()
                    if "no changes" in (e.data or "")
                ]
                if len(no_change_notes) >= 2:
                    error = "coder produced no changes after retries"
                    final = self._finish(
                        story_id,
                        StoryStatus.FAILED,
                        StoryStatus.AI_REVIEW,
                        error=error,
                    )
                    if final == StoryStatus.FAILED:
                        self._cascade_failure(story_id, error)
                    return
                self._finish(
                    story_id,
                    StoryStatus.QUEUED,
                    StoryStatus.AI_REVIEW,
                )
                with session_scope(self.engine) as db2:
                    record_event(
                        db2,
                        story_id,
                        "note",
                        {"reason": "coder produced no changes; requeued", "by": "code-reviewer"},
                    )
                return
            branch_warning_section = ""
            if head_ref and head_ref != f"fubala/{story_id}":
                record_event(
                    db,
                    story_id,
                    "note",
                    {
                        "branch_off_story_branch": True,
                        "head_branch": head_ref,
                        "head_sha": head_sha_now,
                        "expected_branch": f"fubala/{story_id}",
                        "reason": (
                            f"worktree HEAD is on {head_ref}, not "
                            f"fubala/{story_id} — the story branch does not "
                            "carry the coder's commits"
                        ),
                    },
                )
                branch_warning_section = "\n".join(
                    [
                        "## Branch warning",
                        f"The coder's worktree HEAD is on `{head_ref}`, not the "
                        f"story branch `fubala/{story_id}` (HEAD "
                        f"{head_sha_now[:12]}). The diff below is read from the "
                        "worktree files, so it shows the change — but the story "
                        "branch itself carries none of these commits. Factor "
                        "that into your verdict.",
                    ]
                )
            system_prompt = CODE_REVIEWER_PROMPT.read_text()
            # scope pass: only with a project scope; without one the verdict
            # is stored as in_scope / "no scope set" and the model is not asked
            scope_block = scope_prompt_block(db, story.project_id)
            scope_section = ""
            if scope_block:
                epic_scope_block = epic_scope_prompt_block(db, story.epic_id)
                scope_section = "\n".join(
                    [
                        "## Scope pass",
                        "Judge the diff against the scope below. This scope verdict is "
                        "separate from the code verdict.",
                        scope_block,
                        *([epic_scope_block] if epic_scope_block else []),
                        "Definitions:",
                        "- out_of_scope = the diff changes something the project's "
                        "out-of-scope or boundaries text excludes (or another "
                        "repo/cluster/host than the boundaries allow).",
                        "- scope_growth = the diff stays inside the project scope but adds "
                        "behaviour, an area or a setting that neither the story's spec nor "
                        "the epic's in-scope text covers.",
                        "- Anything else is in_scope.",
                        "In your verdict turn, before the `VERDICT:` line, write exactly "
                        f"one line: `{SCOPE_VERDICT_FORMAT}`. The reason quotes the scope "
                        "line it relies on and, for out_of_scope, names each offending "
                        "changed path.",
                    ]
                )
            # a human rejected the previous code: the reviewer must check each
            # point instead of rubber-stamping an approving verdict
            reject_reasons = _code_gate_reasons(db, story_id)
            reason_points = _reason_points(reject_reasons)
            binding_notes = _binding_feedback_notes(db, story_id)
            operator_notes = _without_binding(
                _operator_notes_since(db, story_id), binding_notes
            )
            binding_section = (
                _binding_notes_section(binding_notes)
                + "\nAny decision not implemented in the diff means REJECTED."
                + "\nCode that follows a decision where it differs from the spec "
                "is correct; do not reject it for that."
                if binding_notes
                else ""
            )
            coder_note_section = _coder_note_section(story.coder_note)
            verify_section = ""
            if story.verify_result:
                v = json.loads(story.verify_result)
                verify_section = "\n".join(
                    [
                        "## Verification",
                        f"command `{v.get('command')}` -> "
                        f"{'PASSED' if v.get('passed') else 'FAILED'} "
                        f"after {v.get('attempts')} attempt(s)",
                    ]
                )
                if not v.get("passed"):
                    verify_section += (
                        "\nlast output tail:\n```\n"
                        + trim_output(v.get("output") or "", cap=1500)
                        + "\n```"
                    )
            # the coder stopped on the turn cap in this execution: the
            # reviewer must judge completeness, not only correctness
            turn_cap_section = ""
            for row in db.exec(
                select(StoryEvent)
                .where(
                    StoryEvent.story_id == story_id,
                    StoryEvent.kind.in_(["status", "note"]),
                )
                .order_by(StoryEvent.id.desc())
            ).all():
                try:
                    data = json.loads(row.data)
                except ValueError:
                    data = None
                if not isinstance(data, dict):
                    data = {}
                if row.kind == "note":
                    if data.get("kind") == "coder_turn_cap":
                        turn_cap_section = "\n".join(
                            [
                                "## Turn cap",
                                "The coder hit the turn cap, so the work may be "
                                "incomplete. Check every spec step and acceptance "
                                "item against the diff, and reject if any is missing.",
                            ]
                        )
                        break
                elif (
                    data.get("to") == StoryStatus.EXECUTING
                    and data.get("from") != data.get("to")
                ):
                    break
            model = story.model
            story_title = story.title
            story_spec = (story.spec or "")[:8000]
            review_project = db.get(Project, story.project_id) if story.project_id else None
            graph_on = bool(review_project and review_project.code_graph_enabled)
            change_type = story.change_type
            methods = review_methods.effective(review_project)
            move_method, static_method = methods["move_check"], methods["static"]
            security_method = methods["security"]
            complexity_method = methods["complexity"]
            test_command = pods.match_xdist(
                resolve_test_command(db, story.project_id),
                resolve_verify_command(db, story.project_id, story_id)[0],
            )
            # parsed here while the story is bound to the session; consulted
            # after the review stream to keep a red verify from approving
            verify = None
            if story.verify_result:
                try:
                    verify = json.loads(story.verify_result)
                except (TypeError, ValueError):
                    verify = None

        # the reviewer has its own model and effort settings; empty = the
        # story's model / no flag
        model, phase_error = self._phase_model(settings, "review_model", model)
        if phase_error is not None or model is None:
            self._fail(story_id, phase_error or "review_model: no model")
            return
        review_effort = self._cli_effort(model, settings.get("review_effort"))
        self._defer_phase(story_id, "code_review", model, review_effort)

        # code graph: the impact report of the story diff, in every prompt path
        impact_section = ""
        if graph_on and project_root:
            impact_section = await self._impact_section(
                story_id, project_root, base, settings
            )

        review_cap = int(settings.get("review_max_tool_calls") or 40)
        session_timeout = float(settings.get("review_session_timeout_seconds") or 900)
        test_budget = float(settings.get("review_test_budget_seconds") or 600)
        worktree = workspaces.worktree_path(project_root, story_id)
        raw_changed_tests = review_evidence.changed_test_files(diff)
        # frontend convention: a diff touching frontend/ with a package.json
        # there gets its frontend tests and mutations run by vitest, not pytest
        touched = review_evidence.diff_paths(diff)
        frontend_active = (
            any(p.startswith("frontend/") for p in touched)
            and (worktree / "frontend" / "package.json").is_file()
        )
        frontend_tests: list[str] = []
        if frontend_active:
            frontend_tests = [
                t for t in raw_changed_tests if review_evidence.is_frontend_test(t)
            ]
            raw_changed_tests = [t for t in raw_changed_tests if t not in frontend_tests]
        changed_tests = await asyncio.to_thread(
            review_evidence.select_tests, test_command, raw_changed_tests, worktree
        )
        deny_globs = ToolPolicy.from_settings(settings).denied_patterns()
        bus.publish(
            "story_log", {"story_id": story_id, "text": "[code-review] reviewing diff\n"}
        )
        side_work = self._side_work_reports.get(story_id)
        side_work_section = (
            "## Side work (information, not a requirement)\n" + "\n\n".join(side_work)
            if side_work
            else ""
        )

        memory_block, memory_ids = await self._memory_block(story_id, "reviewer")

        def review_prompt(first_line: str, *tail: str) -> str:
            return "\n".join(
                [
                    first_line,
                    f"# Story: {story_title}",
                    "## Spec",
                    story_spec,
                    verify_section,
                    coder_note_section,
                    *([turn_cap_section] if turn_cap_section else []),
                    *([impact_section] if impact_section else []),
                    *([branch_warning_section] if branch_warning_section else []),
                    *(
                        [_reject_reasons_section(reject_reasons, reason_points)]
                        if reject_reasons
                        else []
                    ),
                    *([binding_section] if binding_section else []),
                    *([_operator_notes_section(operator_notes)] if operator_notes else []),
                    *([scope_section] if scope_section else []),
                    *([memory_block] if memory_block else []),
                    *([side_work_section] if side_work_section else []),
                    *tail,
                ]
            )

        # the reviewer always gets the whole diff: in one prompt up to
        # DIFF_CHUNK_SIZE, one file per turn above it
        per_file = len(diff) > DIFF_CHUNK_SIZE
        changed_section = ["## Changed files", *(f"- {p}" for p in touched)]
        if per_file:
            # phase C's request: the header without any diff (the per-file
            # notes follow as the assistant message)
            user_prompt = review_prompt(
                "=== CODE REVIEW REQUEST ===",
                *changed_section,
                "## Diff",
                "The diff was over the single-prompt size, so you inspected it one "
                "file per turn. Your per-file notes and summary follow.",
            )
        else:
            user_prompt = review_prompt(
                "=== CODE REVIEW REQUEST ===",
                "## Diff (unified, vs base)",
                diff,
                "## Your turn",
                "Inspect the change with your read-only tools. Do not give a verdict "
                "yet: end with a `FILES OPENED: <comma-separated paths>` line naming "
                "every changed file you reviewed, then the MUTATIONS block described "
                "in your instructions.",
            )
        await self._memory_given(story_id, "reviewer", memory_ids)
        turn = dict(
            model=model, worktree=worktree, settings=settings, effort=review_effort,
            cap=review_cap, timeout=session_timeout,
        )
        ledger = review_evidence.Ledger(
            changed_tests=changed_tests, raw_changed_tests=raw_changed_tests,
            frontend_tests=frontend_tests, changed_paths=list(touched),
            frontend_lock_changed=(
                frontend_active and "frontend/package-lock.json" in touched
            ),
        )
        # move check: computed here, before phase A, so every rendered ledger
        # carries it; `diff` is the uncapped diff
        if change_type != StoryChangeType.NORMAL:
            if move_method["enabled"]:
                ledger.move_check = await asyncio.to_thread(
                    move_check.detect, diff, move_method["min_block_lines"]
                )
            else:
                ledger.move_check_off = True
        # static: ruff and mypy on the changed .py files, in phase B
        static_lines: dict[str, set[int]] = {}
        if static_method["enabled"]:
            static_lines = review_evidence.python_paths(changed_lines.changed_lines(diff))
        else:
            ledger.static_off = True
        # security: bandit and semgrep on the changed files, in phase B
        security_lines: dict[str, set[int]] = {}
        if security_method["enabled"]:
            security_lines = changed_lines.changed_lines(diff)
        else:
            ledger.security_off = True
        # complexity: vulture, radon and lizard run here in the backend (they
        # only parse source), before phase A, on the uncapped diff
        if complexity_method["enabled"]:
            against = await asyncio.to_thread(
                workspaces._diff_base, project_root, story_id, base
            )
            ledger.complexity = await asyncio.to_thread(
                self._complexity_runs,
                worktree, against, changed_lines.changed_lines(diff), complexity_method,
            )  # fmt: skip
        else:
            ledger.complexity_off = True
        # diff coverage: measured in phase B, during the changed-test run
        coverage_lines: tuple[dict[str, list[int]], float] | None = None
        if methods["diff_coverage"]["enabled"]:
            coverage_lines = (
                review_evidence.changed_python_lines(diff),
                methods["diff_coverage"]["min_percent"],
            )
            ledger.diff_coverage_error = "no changed-test run"
        else:
            ledger.diff_coverage_off = True
        flags = review_evidence.SessionFlags()
        review_a = c_text = retry_text = ""
        verdict = reason = None
        try:
            # ---- phase A: inspect (model slot) ---------------------------
            if per_file:
                # one independent turn per file (system plus that file's
                # prompt, so the context stays bounded), then a summary turn
                file_diffs = split_diff_files(diff)
                notes: list[str] = []
                for k, file_diff in enumerate(file_diffs, 1):
                    path = (review_evidence.diff_paths(file_diff) or ["(no path)"])[0]
                    label = f"file {k}/{len(file_diffs)}: {path}"
                    f = await self._review_turn(
                        story_id,
                        [
                            {"role": "system", "content": system_prompt},
                            {
                                "role": "user",
                                "content": review_prompt(
                                    f"=== CODE REVIEW REQUEST ({label}) ===",
                                    *changed_section,
                                    "## Diff (unified, vs base; this file only, whole)",
                                    file_diff,
                                    "## Your turn",
                                    "Inspect this file's change with your read-only "
                                    "tools; every other changed file gets its own turn. "
                                    "No verdict, no MUTATIONS block and no 'Reason N:' "
                                    "lines in this turn: write your notes on this file "
                                    "and end with a `FILES OPENED: <comma-separated "
                                    "paths>` line naming the changed files you reviewed.",
                                ),
                            },
                        ],
                        tools_on=True, phase="code_review", **turn,
                    )
                    notes.append(f"### Review of {label}\n\n{f.text.strip()}")
                    flags.timed_out = flags.timed_out or f.timed_out
                    flags.turn_cap = flags.turn_cap or f.turn_cap
                review_a = "\n\n".join(notes)
                if not (flags.timed_out or flags.turn_cap):
                    a = await self._review_turn(
                        story_id,
                        [
                            {"role": "system", "content": system_prompt},
                            {
                                "role": "user",
                                "content": review_prompt(
                                    "=== CODE REVIEW SUMMARY ===",
                                    *changed_section,
                                    "## Per-file notes",
                                    review_a,
                                    "## Your turn",
                                    "Every changed file was inspected in its own turn; "
                                    "your notes are above. Do not give a verdict yet: "
                                    "summarise the review and end with the MUTATIONS "
                                    "block described in your instructions.",
                                ),
                            },
                        ],
                        tools_on=True, phase="code_review", **turn,
                    )
                    review_a = "\n\n".join([review_a, a.text])
                    flags.timed_out, flags.turn_cap = a.timed_out, a.turn_cap
            else:
                a = await self._review_turn(
                    story_id,
                    [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    tools_on=True, phase="code_review", **turn,
                )
                review_a = a.text
                flags.timed_out, flags.turn_cap = a.timed_out, a.turn_cap
            if not (flags.timed_out or flags.turn_cap):
                # ---- phase B: evidence (test slot, no model slot) ------------
                ledger.mutations_block, entries = review_evidence.parse_mutations(review_a)
                resolve = functools.partial(
                    review_evidence.resolve_entry_tests,
                    worktree=worktree, command=test_command, frontend=frontend_active,
                )
                entries, ledger.test_paths = await asyncio.to_thread(resolve, entries)
                wrong = [t for t in ledger.test_paths if t.new is None]
                if wrong:
                    # one turn to correct them while it still counts
                    fix = await self._review_turn(
                        story_id,
                        [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                            {"role": "assistant", "content": review_a or "(no output)"},
                            {"role": "user", "content": _test_path_prompt(wrong)},
                        ],
                        tools_on=True, phase="code_review_nudge", **turn,
                    )
                    _, fixed = review_evidence.parse_mutations(fix.text)
                    if fixed and not (fix.timed_out or fix.turn_cap):
                        review_a = "\n\n".join([review_a, fix.text])
                        entries, ledger.test_paths = await asyncio.to_thread(resolve, fixed)
                await self._review_evidence(
                    story_id, ledger, entries,
                    worktree=worktree, project_root=project_root,
                    test_command=test_command, deny_globs=deny_globs,
                    budget=test_budget, settings=settings,
                    frontend=frontend_active, static_lines=static_lines,
                    security_lines=security_lines,
                    min_severity=security_method["min_severity"],
                    diff=diff, mutation_method=methods["mutation"],
                    diff_coverage=coverage_lines,
                )
                # ---- phase C: verdict (model slot) ---------------------------
                c_messages = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                    {"role": "assistant", "content": review_a or "(no output)"},
                    {
                        "role": "user",
                        "content": "\n".join(
                            [
                                "=== REVIEW EVIDENCE ===",
                                review_evidence.render_section(ledger),
                                "Only this ledger counts as evidence. Conclude with your "
                                "verdict as the last line: exactly 'VERDICT: APPROVED', "
                                "'VERDICT: CHANGES REQUESTED - <one-line reason>' or "
                                "'VERDICT: INCOMPLETE - <missing evidence>'. INCOMPLETE "
                                "means evidence was missing; 'VERDICT: REJECTED - <reason>' "
                                "is still accepted as changes requested.",
                                *(
                                    [
                                        "Before the VERDICT line, write the scope pass "
                                        f"line: '{SCOPE_VERDICT_FORMAT}'."
                                    ]
                                    if scope_block
                                    else []
                                ),
                            ]
                        ),
                    },
                ]
                c = await self._review_turn(
                    story_id, c_messages, tools_on=True, phase="code_review_verdict", **turn
                )
                flags.timed_out, flags.turn_cap = c.timed_out, c.turn_cap
                c_text = c.text
                verdict, reason = parse_verdict(c_text, allow_incomplete=True)
                if verdict is None and not (flags.timed_out or flags.turn_cap):
                    # A review with no parsable VERDICT line used to be
                    # fail-open approved at the human gate. Give the reviewer
                    # exactly one corrective retry (multi-turn, so we don't
                    # replay an identical prompt that would reproduce the same
                    # truncation) and still reject if it stays verdict-less: a
                    # human can approve.
                    bus.publish(
                        "story_log",
                        {
                            "story_id": story_id,
                            "text": "[code-review] no verdict; asking for one\n",
                        },
                    )
                    retry_prompt = "\n".join(
                        [
                            "=== CODE REVIEW VERDICT REQUIRED ===",
                            "Your previous reply contained no parsable verdict line, so "
                            "it cannot be recorded as an approval.",
                            "Reply again, concluding with exactly one line "
                            "'VERDICT: APPROVED', "
                            "'VERDICT: CHANGES REQUESTED - <one-line reason>' or "
                            "'VERDICT: INCOMPLETE - <missing evidence>'. INCOMPLETE means "
                            "evidence was missing; 'VERDICT: REJECTED - <reason>' is still "
                            "accepted as changes requested.",
                            "That final line is mandatory; nothing may follow it.",
                        ]
                    )
                    r = await self._review_turn(
                        story_id,
                        [
                            *c_messages,
                            {"role": "assistant", "content": c_text or "(no output)"},
                            {"role": "user", "content": retry_prompt},
                        ],
                        tools_on=False, phase="code_review_nudge", **turn,
                    )
                    retry_text = r.text
                    verdict, reason = parse_verdict(retry_text, allow_incomplete=True)
        except _ReviewPodGone:
            ledger.pod_unavailable = True
        await self._memory_cited(story_id, "reviewer", "\n".join((review_a, c_text, retry_text)))
        # scope pass: stored once here, before any verdict branching, so every
        # exit path overwrites a stale verdict
        if not scope_block:
            scope_verdict, scope_reason = SCOPE_IN, "no scope set"
        else:
            scope_verdict, scope_reason = parse_scope_verdict(c_text)
            if scope_verdict is None:
                scope_verdict, scope_reason = parse_scope_verdict(retry_text)
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is not None:
                story.scope_verdict = scope_verdict
                story.scope_verdict_reason = scope_reason[:2000] if scope_reason else None
                story.scope_verdict_at = utcnow() if scope_verdict else None
                db.add(story)
            if scope_verdict is None:
                record_event(
                    db,
                    story_id,
                    "note",
                    {"reason": "scope pass produced no verdict", "by": "code-reviewer"},
                )
        review = "\n\n".join(
            part
            for part in (
                review_a.strip(),
                # the ledger's own words: rendered from what Fubala ran
                review_evidence.render_section(ledger).strip(),
                f"## Verdict turn\n\n{c_text.strip()}" if c_text.strip() else "",
                (
                    f"## Retry after missing verdict\n\n{retry_text.strip()}"
                    if retry_text.strip()
                    else ""
                ),
            )
            if part
        )
        if verdict is None and not (
            flags.timed_out or flags.turn_cap or ledger.pod_unavailable
        ):
            with session_scope(self.engine) as db:
                record_event(
                    db,
                    story_id,
                    "note",
                    {"reason": "code review produced no verdict", "by": "code-reviewer"},
                )
            self._finish_code_review(
                story_id,
                StoryStatus.HUMAN_REVIEW,
                review,
                "rejected",
                "code review produced no verdict",
            )
            return
        # human reject reasons: an unanswered, explicitly-not-addressed or
        # hedged point overrides even an approving verdict — the reviewer
        # checked the human's points and left one unhandled. A reply with no
        # per-reason lines at all ⇒ trust the verdict (fail-open parity with
        # the spec review's `_uncovered_ac`).
        if reason_points and verdict == "approved":
            unaddressed = _unaddressed_reason(review, reason_points)
            if unaddressed is not None:
                verdict, reason = "rejected", unaddressed
        # the opened-files list comes from the reviewer's turns only, never
        # from the ledger section
        reviewer_turns = "\n".join((review_a, c_text, retry_text))
        opened = review_evidence.parse_files_opened(reviewer_turns)
        ledger.files_unopened = (
            None if opened is None else [p for p in touched if p not in opened]
        )
        ledger.checklist_missing = review_evidence.checklist_missing(reviewer_turns)
        # move check: a move_only story with a non-move line, or whose check
        # did not see the full diff, cannot be approved; refactor only reports
        move = ledger.move_check
        if (
            change_type == StoryChangeType.MOVE_ONLY
            and move is not None
            and (move.non_move or move.incomplete)
        ):
            verdict, reason = "rejected", (
                "move check: incomplete diff"
                if move.incomplete
                else f"move check: {len(move.non_move)} non-move lines"
            )
        decision, cause = review_evidence.decide(verdict, ledger, flags, reason)
        # every decision gets its Basis line; the Result line is for incomplete only
        review = review.replace(
            review_evidence.render_section(ledger).strip(),
            review_evidence.render_section(
                ledger,
                cause if decision == "incomplete" else None,
                review_evidence.verdict_basis(decision, cause, ledger),
            ).strip(),
            1,
        )
        if decision == "rejected" and verdict != "rejected":
            # diff coverage below min_percent: changes requested, lines named
            verdict, reason = "rejected", cause
        if verdict == "rejected":
            # loop guard: a coder/reviewer pair that keeps disagreeing over
            # the same unanswered point must not ping-pong forever — after
            # CODE_REVIEW_REJECT_LIMIT consecutive rejections the story parks
            # at the human gate naming what is still open (precedent:
            # spec_reject_limit). Counted since the last human touch (spec
            # approval or a fresh code-gate reject), so a human objection
            # restarts the conversation.
            with session_scope(self.engine) as db:
                prior_rejects = _code_review_rejects(db, story_id)
            if prior_rejects >= CODE_REVIEW_REJECT_LIMIT:
                still_open = (
                    _unaddressed_reason(review, reason_points)
                    or (reason or "rejected by code reviewer")
                )
                park_text = (
                    f"code review rejected {prior_rejects} times in a row: "
                    f"{still_open}"
                )
                with session_scope(self.engine) as db:
                    record_event(
                        db,
                        story_id,
                        "note",
                        {"reason": park_text, "by": "code-reviewer"},
                    )
                self._finish_code_review(
                    story_id,
                    StoryStatus.HUMAN_REVIEW,
                    review,
                    verdict,
                    reason,
                    error=park_text,
                )
                # the auto code gate runs here too: a rejected review fails
                # `ai_code_review_approved`, and the gate contract (any
                # failed check parks with the check named) must hold on this
                # route as well as on the approving one
                self._maybe_auto_code_gate(story_id, review, verdict)
                return
            self._finish_code_review(story_id, StoryStatus.QUEUED, review, verdict, reason)
            with session_scope(self.engine) as db:
                record_event(
                    db,
                    story_id,
                    "note",
                    {
                        "reason": reason or "rejected by code reviewer",
                        "by": "code-reviewer",
                        # the loop guard's counter key: a park note (above)
                        # deliberately omits it, so parking never inflates a
                        # future count
                        "code_review_reject": True,
                    },
                )
            return
        # A red verify can never be approved: force a rejection at the human
        # gate instead of trusting the reviewer's verdict. Fix rounds are
        # already exhausted by construction (the story only reaches review
        # after `_verify_and_fix` gives up), so requeueing to the coder would
        # loop forever — mark rejected and let the human decide (their approve
        # needs override_verify + justification while verify_result is red).
        verify_failed = (
            bool(verify)
            and verify.get("applicable") is not False
            and not verify.get("passed", True)
        )
        if verify_failed:
            reason_text = (
                "verify failed after "
                f"{verify.get('attempts')} attempts: "
                f"{_first_failure_line(str(verify.get('output') or ''))}"
            )
            with session_scope(self.engine) as db:
                record_event(db, story_id, "note", {"reason": reason_text, "by": "code-reviewer"})
            self._finish_code_review(
                story_id, StoryStatus.HUMAN_REVIEW, review, "rejected", reason_text
            )
            # the auto code gate still runs here: `verify_green` is one of its
            # checks, so a red verify must park with that check named in the
            # note (and the gate_auto event) rather than only as a review
            # rejection. The verdict passed is the reviewer's OWN parsed
            # verdict — the forced "rejected" above is bookkeeping for the
            # human gate, not the reviewer's opinion, and the note must name
            # exactly the checks that actually failed.
            self._maybe_auto_code_gate(story_id, review, verdict)
            return
        if decision == "incomplete":
            # the review could not be completed with evidence: a human decides.
            # Never requeued to the coder (nothing was found wrong), never
            # approved, and the auto code gate fails `ai_code_review_approved`.
            with session_scope(self.engine) as db:
                record_event(
                    db,
                    story_id,
                    "note",
                    {
                        "reason": f"code review incomplete: {cause}",
                        "by": "code-reviewer",
                        "review_incomplete": True,
                    },
                )
            self._finish_code_review(
                story_id, StoryStatus.HUMAN_REVIEW, review, "incomplete", cause
            )
            self._maybe_auto_code_gate(story_id, review, "incomplete")
            return
        self._finish_code_review(story_id, StoryStatus.HUMAN_REVIEW, review, verdict, None)
        # ---- code gate auto -------------------------------------------
        # An approving code review would park the story at the human gate;
        # with gate_code == "auto" the machine checks decide instead. All
        # green -> land through the same code-gate branch a human approve
        # takes (merge or push+PR). Any fail -> stay at the human gate with
        # the failed checks named in a note. Runs ONLY here, at this
        # transition — never on land-poller bounces.
        self._maybe_auto_code_gate(story_id, review, verdict)

    def _finish_code_review(
        self,
        story_id: str,
        status: str,
        review: str,
        verdict: str,
        reason: str | None,
        *,
        error: str | None = None,
    ) -> None:
        """Every code-review finish: the final verdict is written into the
        review's verdict line and `ai_verdict` is parsed back from that text,
        so the stored field and the stored text cannot disagree."""
        review = review_evidence.set_verdict_line(
            review, review_evidence.verdict_line(verdict, reason)
        )
        self._finish(
            story_id,
            status,
            StoryStatus.AI_REVIEW,
            ai_review=review,
            ai_verdict=parse_verdict(review, allow_incomplete=True)[0],
            error=error,
        )

    # ---- code review as a tool-using session ------------------------------

    @staticmethod
    def _review_local_forbidden(settings: dict) -> bool:
        """In pod mode, and in the cluster in verify mode, the review never
        runs tests, mutations or graph builds on the server."""
        mode = str(settings.get("run_executor") or "")
        return mode == "pod" or (mode == "verify" and bool(pods.backend_node()))

    async def _ensure_review_pod(self, story_id: str, settings: dict) -> None:
        """The review's worker pod, placed like the spec phase's: built lazily,
        behind the backend-node fallback gate (requeues when the dev node is
        full). In pod mode a pod that cannot be had is PodUnavailable: it never
        degrades to a local run."""
        mode = str(settings.get("run_executor") or "")
        if mode not in ("verify", "pod"):
            self._clear_start_clock(story_id)
            return
        if story_id not in self._executors:
            executor = self._make_executor(story_id, asyncio.get_running_loop())
            if executor is not None:
                self._executors[story_id] = executor
        executor = self._executors.get(story_id)
        forbidden = self._review_local_forbidden(settings)
        if (mode == "pod" or forbidden) and executor is None:
            # preflight failed (no worker image, POD_* env missing): the API
            # pod must not run the review
            self._review_pod_unavailable(story_id, None, "no worker pod executor")
        if story_id not in self._gated:
            if not await self._fallback_gate(story_id):
                raise _HeadlessRequeued()  # requeued: the dev node is full
            self._gated.add(story_id)
        if executor is not None and (executor.mode == "pod" or forbidden) and executor.disabled:
            self._review_pod_unavailable(story_id, executor, "no worker pod could be had")

    def _review_pod_unavailable(
        self, story_id: str, executor: pods.PodExecutor | None, cause: str
    ) -> None:
        """No worker pod for the review. In pod mode the story waits in
        ai_review, without a cap (raises _HeadlessRequeued). In verify mode it
        is requeued once; the second time raise _ReviewPodGone so the review
        ends `incomplete`. Never runs anything locally."""
        if executor is None:
            gone = story_id not in self._running
        else:
            gone = not self._still_this_run(story_id, executor)
        if gone:
            raise _HeadlessAborted()  # cancel took the story over
        if self._pod_mode():
            with session_scope(self.engine) as db:
                story = db.get(Story, story_id)
                if story is None or story.status != StoryStatus.AI_REVIEW:
                    raise _HeadlessAborted()
            reason = self._pod_reason(story_id)
            self._wait_for_pod(story_id, reason if executor is None else f"{cause} ({reason})")
            raise _HeadlessRequeued()
        attempt = self._status_flag_count(story_id, "review_pod_requeue") + 1
        if attempt > REVIEW_POD_REQUEUE_CAP:
            raise _ReviewPodGone()
        note = redact_secrets(
            f"worker pod unavailable during the code review: {cause}; "
            f"requeued {attempt}/{REVIEW_POD_REQUEUE_CAP}"
        )
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None or story.status != StoryStatus.AI_REVIEW:
                raise _HeadlessAborted()
            story.status = StoryStatus.QUEUED
            story.error = None
            story.updated_at = utcnow()
            db.add(story)
            record_event(
                db,
                story_id,
                "status",
                {
                    "from": StoryStatus.AI_REVIEW,
                    "to": StoryStatus.QUEUED,
                    "note": note,
                    "review_pod_requeue": True,
                    "attempt": attempt,
                },
            )
            db.add(StoryNote(story_id=story_id, body=note[:8192], author="fubala"))
            payload = story_payload(story)
        bus.publish("story", {"story": payload})
        log.info("story %s requeued: review pod unavailable (%d)", story_id, attempt)
        raise _HeadlessRequeued()

    async def _review_turn(
        self,
        story_id: str,
        messages: list[dict],
        *,
        model: str,
        worktree: Path,
        settings: dict,
        effort: str | None,
        cap: int,
        timeout: float,
        tools_on: bool,
        phase: str,
    ) -> _ReviewTurn:
        """One read-only review session on the story worktree, under one model
        slot (released before the next phase takes a test slot)."""
        self._defer_phase(story_id, phase, model, effort)
        cli_target = self._claude_code_target(model)
        async with self._model_slot(story_id):
            if cli_target is not None:
                return await self._review_cli_turn(
                    story_id, cli_target, messages, worktree, settings,
                    effort=effort, cap=cap, timeout=timeout, tools_on=tools_on, phase=phase,
                )
            return await self._review_agent_turn(
                story_id, model, messages, worktree, settings,
                effort=effort, cap=cap, timeout=timeout, tools_on=tools_on,
            )

    async def _review_cli_turn(
        self, story_id, target, messages, worktree, settings, *,
        effort, cap, timeout, tools_on, phase,
    ) -> _ReviewTurn:
        """Claude Max: one `claude -p` session with Read, Grep, Glob (no tools
        for the nudge). In pod mode it runs in the worker pod and never
        locally; otherwise (local dev) as a child process in the worktree."""
        from .providers import claude_code as cc

        resolved, key = target
        cli_tools = READ_ONLY_CLI_TOOLS if tools_on else ""
        max_turns = cap if tools_on else None
        await self._ensure_review_pod(story_id, settings)
        self._flush_phase(story_id)
        if str(settings.get("run_executor") or "") == "pod":
            return await self._review_pod_session(
                story_id, target, messages, worktree, cli_tools=cli_tools,
                max_turns=max_turns, timeout=timeout, effort=effort,
            )
        tag = f"{story_id}-{phase}"
        try:
            mcp_config = (
                await self._graph_mcp(story_id, worktree, tag)
                if cli_tools and not self._review_local_forbidden(settings)
                else None
            )
            text, usage = await cc.run_cli_agent(
                resolved, key, messages, cwd=str(worktree), cli_tools=cli_tools,
                max_turns=max_turns, timeout=timeout, effort=effort,
                mcp_config=mcp_config, allow_turn_cap=True,
            )
        except cc.CliTimeout:
            return _ReviewTurn(timed_out=True)
        finally:
            code_graph.cleanup(tag)
        bus.publish("story_log", {"story_id": story_id, "text": text})
        return _ReviewTurn(text=text, turn_cap=usage.turn_cap)

    async def _pod_cli_session(
        self, story_id, pod_ex, target, messages, worktree, *,
        cli_tools, max_turns, timeout, effort, max_output_tokens=None,
    ) -> _ReviewTurn:
        """One `claude -p` review session in a worker pod. The pod exceptions
        are the caller's to handle."""
        from .providers import claude_code as cc

        resolved, key = target
        graph_on = bool(cli_tools) and self._code_graph_project(story_id)[1]
        argv, env, prompt = cc.build_cli_session(
            resolved, key, messages, cli_tools=cli_tools, max_turns=max_turns,
            effort=effort, max_output_tokens=max_output_tokens,
            mcp_config=code_graph.pod_mcp_config_json(pods.REPO_DIR) if graph_on else None,
        )
        self._set_watchdog_floor(story_id, timeout + pods.EXEC_MARGIN + 300.0)
        try:
            rc, out, err = await asyncio.to_thread(
                pod_ex.run_cli_session, argv, env, prompt, timeout, worktree
            )
        finally:
            self._clear_watchdog_floor(story_id)
        if rc == 124:
            return _ReviewTurn(timed_out=True)
        text, usage = cc.parse_cli_result(
            resolved.provider.id, key, rc, out, err, allow_turn_cap=True,
            model=resolved.canonical, max_output_tokens=max_output_tokens,
        )
        bus.publish("story_log", {"story_id": story_id, "text": text})
        return _ReviewTurn(text=text, turn_cap=usage.turn_cap)

    async def _review_pod_session(
        self, story_id, target, messages, worktree, *, cli_tools, max_turns, timeout, effort
    ) -> _ReviewTurn:
        """`_pod_cli_session` in the run's pod, for a spec or code review."""
        pod_ex = self._executors.get(story_id)
        if pod_ex is None or pod_ex.mode != "pod":
            self._review_pod_unavailable(story_id, pod_ex, "no worker pod executor")
        try:
            return await self._pod_cli_session(
                story_id, pod_ex, target, messages, worktree, cli_tools=cli_tools,
                max_turns=max_turns, timeout=timeout, effort=effort,
            )
        except pods.PodUnavailable:
            self._review_pod_unavailable(story_id, pod_ex, "the session could not start")
        except pods.FallbackCapFull as e:
            self._requeue_fallback_wait(story_id, 0, note=getattr(e, "note", None))
            raise _HeadlessRequeued() from None
        except pods.PodRunLost as e:
            if self._requeue_pod_lost(story_id, str(e), pod_ex):
                raise _HeadlessRequeued() from None
            if self._still_this_run(story_id, pod_ex):
                self._fail_infrastructure(story_id, f"worker pod lost mid-run: {e}")
            raise _HeadlessAborted() from None

    async def _review_agent_turn(
        self, story_id, model, messages, worktree, settings, *,
        effort, cap, timeout, tools_on,
    ) -> _ReviewTurn:
        """Other models: one tool-less gateway call; the diff is in the prompt."""
        self._flush_phase(story_id)
        result, timed_out = await self._one_shot_turn(
            story_id, model, messages, settings,
            timeout=timeout, max_output_tokens=None, effort=effort,
        )
        return _ReviewTurn(
            text=result.text if result.complete else "",
            timed_out=timed_out,
            turn_cap=False,
        )

    @staticmethod
    def _complexity_runs(
        worktree: Path, base: str, changed: dict[str, set[int]], method: dict
    ) -> list[complexity_review.ComplexityRun]:
        """Blocking: vulture over the worktree, and radon (changed .py files)
        and lizard (other changed files it supports) at `base` and at head.
        The base contents go to a temp dir, removed in a `finally`."""

        def run(cwd: Path, *args: str) -> tuple[int, str]:
            # -I: the worktree (the cwd) must not be on the tool's sys.path
            try:
                res = subprocess.run(
                    [sys.executable, "-I", "-m", *args],
                    cwd=cwd, capture_output=True, text=True, errors="replace",
                    timeout=complexity_review.TOOL_TIMEOUT_S,
                    env=workspaces.scrub_child_env(dict(os.environ)),
                )  # fmt: skip
            except subprocess.TimeoutExpired:
                return 124, ""
            except OSError as e:
                return 127, str(e)
            return res.returncode, res.stdout + (res.stderr if res.returncode else "")

        # vulture matches its excludes against absolute paths: anchor them to
        # the worktree, which itself sits under .fubala-worktrees
        root = glob.escape(str(worktree.resolve()))
        exclude = ",".join(
            f"{root}{sep}{name}/*"
            for name in complexity_review.VULTURE_EXCLUDE_DIRS
            for sep in ("/", "/*/")
        )
        runs = [
            complexity_review.vulture_run(
                *run(
                    worktree, "vulture", ".",
                    "--min-confidence", str(method["min_confidence"]),
                    "--exclude", exclude,
                ),
                changed,
            )  # fmt: skip
        ]
        # a changed path that is no file in the worktree is skipped
        paths = sorted(p for p in changed if (worktree / p).is_file())
        tools = (
            ("radon", ("radon", "cc", "-j"), [p for p in paths if p.endswith(".py")]),
            (
                "lizard",
                ("lizard", "--csv"),
                [p for p in paths if Path(p).suffix in complexity_review.LIZARD_EXTENSIONS],
            ),
        )
        scratch = Path(tempfile.mkdtemp(prefix="fubala-complexity-"))
        try:
            for tool, command, files in tools:
                if not files:
                    continue
                at_base = []
                for path in files:
                    # absent at base (a new file) or not text: no base side
                    with contextlib.suppress(workspaces.WorkspaceError, ValueError):
                        text = workspaces._git(worktree, "show", f"{base}:{path}")
                        (scratch / path).parent.mkdir(parents=True, exist_ok=True)
                        (scratch / path).write_text(text)
                        at_base.append(path)
                runs.append(
                    complexity_review.cc_run(
                        tool,
                        run(scratch, *command, *at_base) if at_base else None,
                        run(worktree, *command, *files),
                        changed,
                        method["max_cc_growth"],
                    )
                )
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        return runs

    async def _review_evidence(
        self,
        story_id: str,
        ledger: review_evidence.Ledger,
        entries: list[dict],
        *,
        worktree: Path,
        project_root: str,
        test_command: str,
        deny_globs: tuple[str, ...],
        budget: float,
        settings: dict,
        frontend: bool = False,
        static_lines: dict[str, set[int]] | None = None,
        security_lines: dict[str, set[int]] | None = None,
        min_severity: str = "medium",
        diff: str = "",
        mutation_method: dict | None = None,
        diff_coverage: tuple[dict[str, list[int]], float] | None = None,
    ) -> None:
        """Phase B: ruff and mypy on the changed .py files (`static_lines`,
        when the method is on), bandit and semgrep on the changed files
        (`security_lines`, likewise), the changed tests (under coverage when
        `diff_coverage` gives the changed lines and `min_percent`), then at
        most MAX_MUTATIONS mutations of the reviewer plus the generated ones
        (`review_methods.mutation`, a count scaled to the changed source
        lines), run by Fubala under one test slot and `budget` seconds,
        recorded in `ledger`. The model slot is not held (the sessions on
        either side release theirs)."""
        valid: list[tuple[review_evidence.Mutation, bytes]] = []
        for entry in entries[: review_evidence.MAX_MUTATIONS]:
            mutation, data, why = await asyncio.to_thread(
                review_evidence.validate_mutation, entry, worktree, deny_globs
            )
            if mutation is None or data is None:
                ledger.refused.append((entry, why or "refused"))
            else:
                valid.append((mutation, data))
        if mutation_method and mutation_method["enabled"]:
            n_lines = len(review_evidence.changed_source_lines(diff))
            count = review_evidence.mutation_count(
                n_lines, mutation_method, move_check.TRUNCATION_MARKER in diff
            )
            picked = {(m.path, m.line) for m, _ in valid}
            generated = 0
            # extra candidates stand in for the ones a hand-picked entry covers
            for entry in await asyncio.to_thread(
                review_evidence.generate_mutations, diff, worktree, count + len(picked)
            ):
                if generated >= count:
                    break
                if (entry["path"], entry["line"]) in picked:
                    continue
                mutation, data, _why = await asyncio.to_thread(
                    review_evidence.validate_mutation, entry, worktree, deny_globs
                )
                if mutation is not None and data is not None:
                    mutation.generated = True
                    valid.append((mutation, data))
                    generated += 1
            if generated:
                ledger.generated_target = count
                ledger.changed_source_lines = n_lines
        if not test_command:
            ledger.no_test_command = True
        security_lines = security_lines or {}
        if not static_lines and not security_lines and ledger.no_test_work(test_command, valid):
            return
        await self._ensure_review_pod(story_id, settings)
        executor = self._executors.get(story_id)
        forbidden = self._review_local_forbidden(settings)
        if executor is not None and executor.disabled and not forbidden:
            executor = None  # local dev, verify mode only: pod mode raised above
        bus.publish(
            "story_log", {"story_id": story_id, "text": "[code-review] running evidence\n"}
        )
        short = await asyncio.to_thread(
            review_evidence.short_review_run,
            test_command, ledger.changed_tests, [m for m, _ in valid], worktree, frontend,
        )
        async with self._test_slot(story_id, short=short, executor=executor):
            # a frontend baseline may follow the backend one, each up to `budget`,
            # and a timed-out backend one is followed by the named files
            baselines = (
                (3 if ledger.frontend_tests else 2)
                + (2 if static_lines else 0)
                + (2 if security_lines else 0)
            )
            self._set_watchdog_floor(
                story_id, baselines * budget + pods.EXEC_MARGIN + 300.0
            )
            try:
                try:
                    await asyncio.to_thread(
                        self._review_commands, story_id, ledger, valid, worktree,
                        project_root, test_command, budget, executor, frontend,
                        static_lines, security_lines, min_severity, diff_coverage,
                    )
                except pods.FallbackCapFull as e:
                    self._requeue_fallback_wait(
                    story_id, pods.fallback_cap(settings), note=getattr(e, "note", None)
                )
                    raise _HeadlessRequeued() from None
                except pods.PodUnavailable:
                    if (
                        forbidden
                        or executor is None
                        or executor.mode == "pod"
                        or pods.local_fallback_disabled(executor.settings)
                    ):
                        self._review_pod_unavailable(
                            story_id, executor, "the evidence run could not start"
                        )
                    ledger.test_run, ledger.mutations = None, []
                    ledger.frontend_test_run = None
                    ledger.skipped = []
                    ledger.over_budget = False
                    ledger.static = []
                    ledger.security = []
                    await asyncio.to_thread(
                        self._review_commands, story_id, ledger, valid, worktree,
                        project_root, test_command, budget, None, frontend,
                        static_lines, security_lines, min_severity, diff_coverage,
                    )
            finally:
                self._clear_watchdog_floor(story_id)
                ledger.generated_count = sum(m.generated for m in ledger.mutations)

    @staticmethod
    def _coverage_baseline(
        run_tests: Callable[[str, float], tuple[int, str]],
        command: str,
        budget: float,
        ledger: review_evidence.Ledger,
        diff_coverage: tuple[dict[str, list[int]], float],
    ) -> tuple[int, str, float]:
        """The changed-test baseline under `coverage run`: (rc, output,
        seconds) of the baseline, with the diff coverage or the cause there is
        none in `ledger`. Without coverage the plain `command` is the
        baseline, exactly as with the method off."""
        changed, min_percent = diff_coverage
        commands = (
            review_evidence.coverage_commands(command)
            if review_evidence._PY_RUNNERS.search(command)
            else None
        )
        deadline = time.monotonic() + budget  # the probe and the report together
        wrapped = False
        if commands is None:
            ledger.diff_coverage_error = "unsupported test command"
        else:
            rc, _ = run_tests(commands[0], budget)
            wrapped = rc == 0
            if not wrapped:
                ledger.diff_coverage_error = (
                    "coverage probe timed out" if rc == 124 else "coverage not installed"
                )
        try:
            started = time.monotonic()
            rc, out = run_tests(commands[1] if wrapped else command, budget)
            if wrapped and any(s in out for s in review_evidence.COVERAGE_MISSING):
                wrapped = False
                ledger.diff_coverage_error = "coverage not installed"
                started = time.monotonic()
                rc, out = run_tests(command, budget)
            seconds = time.monotonic() - started
            if wrapped:
                left = deadline + seconds - time.monotonic()
                report_rc, report = (
                    run_tests(commands[2], left) if left >= 1.0 else (124, "")
                )
                if report_rc == 124:
                    ledger.diff_coverage_error = "coverage report timed out"
                elif report_rc != 0:
                    ledger.diff_coverage_error = f"coverage report failed (rc {report_rc})"
                else:
                    try:
                        data, _ = json.JSONDecoder().raw_decode(report, report.index("{"))
                    except ValueError:
                        data = None
                    if isinstance(data, dict) and isinstance(data.get("files"), dict):
                        ledger.diff_coverage_error = ""
                        ledger.diff_coverage = review_evidence.diff_coverage(
                            changed, data, min_percent
                        )
                    else:
                        ledger.diff_coverage_error = "unparsable coverage JSON"
            return rc, out, seconds
        finally:
            if commands is not None:
                # the data files, in the pod or the scratch checkout
                with contextlib.suppress(Exception):
                    run_tests(review_evidence.COVERAGE_CLEANUP, 30.0)

    def _review_commands(
        self,
        story_id: str,
        ledger: review_evidence.Ledger,
        valid: list[tuple[review_evidence.Mutation, bytes]],
        worktree: Path,
        project_root: str,
        test_command: str,
        budget: float,
        executor: pods.PodExecutor | None,
        frontend: bool = False,
        static_lines: dict[str, set[int]] | None = None,
        security_lines: dict[str, set[int]] | None = None,
        min_severity: str = "medium",
        diff_coverage: tuple[dict[str, list[int]], float] | None = None,
    ) -> None:
        """Blocking part of phase B. Pod: everything in the worker pod
        (PodUnavailable propagates). In-process (local dev only): a scratch
        detached checkout of the snapshot commit, removed in a `finally`."""
        scratch: Path | None = None
        env = None
        ledger.full_timeout = None
        if diff_coverage is not None:
            # a second pass (after PodUnavailable) starts clean
            ledger.diff_coverage = None
            ledger.diff_coverage_error = "no changed-test run"
        if executor is not None and executor.is_pod:
            executor.prepare()
            executor.sync_workspace(worktree)

            def run_tests(command: str, timeout: float) -> tuple[int, str]:
                return executor.run(pods.add_maxprocesses(command), "", None, timeout)

            def run_mutation(m, data: bytes, command: str, timeout: float) -> tuple[int, str]:
                return executor.run_mutation(m.path, data, command, timeout)

        else:
            _, sha = workspaces.snapshot_bundle(worktree, story_id)
            scratch = Path(tempfile.mkdtemp(prefix="fubala-review-"))
            env = workspaces.scrub_child_env(
                {**os.environ, **workspaces.shared_cache_env(project_root)}
            )
            local = procs.LocalExecutor(scratch, story_id)
            try:
                workspaces._git(worktree, "worktree", "add", "--detach", str(scratch), sha)
            except BaseException:
                shutil.rmtree(scratch, ignore_errors=True)
                raise

            def run_tests(command: str, timeout: float) -> tuple[int, str]:
                return local.run(command, "", env, timeout)

            def run_mutation(m, data: bytes, command: str, timeout: float) -> tuple[int, str]:
                target = scratch / m.path
                try:
                    target.write_bytes(data)
                    return local.run(command, "", env, timeout)
                finally:
                    with contextlib.suppress(workspaces.WorkspaceError):
                        workspaces._git(scratch, "checkout", "--", m.path)

        # frontend mutations run vitest, never the project's test command
        is_front = [frontend and review_evidence.is_frontend_source(m.path) for m, _ in valid]
        selected = [
            [] if front else review_evidence.select_tests(test_command, m.tests, worktree)
            for (m, _), front in zip(valid, is_front, strict=True)
        ]
        force_install = ledger.frontend_lock_changed  # npm ci once, then node_modules
        try:
            if budget < 1.0:
                ledger.over_budget = True  # not enough time to start a run
                return
            if static_lines:
                # through run_tests: the pod or the scratch checkout
                for tool, base in review_evidence.STATIC_COMMANDS:
                    rc, out = run_tests(
                        review_evidence.scope_command(base, sorted(static_lines)), budget
                    )
                    ledger.static.append(
                        review_evidence.static_run(tool, rc, out, static_lines)
                    )
            for tool, base in review_evidence.SECURITY_COMMANDS if security_lines else ():
                # bandit only scans Python
                paths = sorted(
                    p for p in security_lines if tool != "bandit" or p.endswith(".py")
                )
                if not paths:
                    continue
                rc, out = run_tests(review_evidence.scope_command(base, paths), budget)
                ledger.security.append(
                    review_evidence.security_run(tool, rc, out, security_lines, min_severity)
                )
            if ledger.no_test_work(test_command, valid):
                return
            baseline_tests = list(ledger.changed_tests)
            # what a mutation without tests of its own runs
            untargeted = ledger.changed_tests
            if not baseline_tests and ledger.raw_changed_tests:
                baseline_tests = list(dict.fromkeys(t for tests in selected for t in tests))
                ledger.baseline_from_mutations = bool(baseline_tests)
            baseline_s: float | None = None
            red: dict[bool, str] = {}  # is-frontend -> why its baseline is red
            if baseline_tests:
                command = review_evidence.scope_command(test_command, baseline_tests)
                if diff_coverage is None:
                    started = time.monotonic()
                    rc, out = run_tests(command, budget)
                    baseline_s = time.monotonic() - started
                else:
                    rc, out, baseline_s = self._coverage_baseline(
                        run_tests, command, budget, ledger, diff_coverage
                    )
                ran = baseline_tests
                named = list(
                    dict.fromkeys(
                        t
                        for tests, front in zip(selected, is_front, strict=True)
                        if not front
                        for t in tests
                    )
                )
                if rc == 124 and named and set(named) != set(baseline_tests):
                    # too big for the budget: the files the mutations name
                    if (
                        executor is not None
                        and executor.is_pod
                        and executor.pod_name is None
                    ):
                        executor.prepare()
                        executor.sync_workspace(worktree)
                    ledger.full_timeout = (
                        command, [t for t in baseline_tests if t not in named]
                    )
                    ran = untargeted = named
                    command = review_evidence.scope_command(test_command, named)
                    started = time.monotonic()
                    rc, out = run_tests(command, budget)
                    baseline_s = time.monotonic() - started
                    if diff_coverage is not None:
                        ledger.diff_coverage = None
                        ledger.diff_coverage_error = "changed tests timed out"
                ledger.test_run = review_evidence.TestRun(command, rc, list(ran), out)
                if rc != 0:
                    # mutations on a red baseline prove nothing
                    red[False] = f"the changed-test baseline failed (rc {rc})"
            frontend_s: float | None = None
            if ledger.frontend_tests:
                command = review_evidence.frontend_command(ledger.frontend_tests, force_install)
                force_install = False
                started = time.monotonic()
                rc, out = run_tests(command, budget)
                frontend_s = time.monotonic() - started
                ledger.frontend_test_run = review_evidence.TestRun(
                    command, rc, list(ledger.frontend_tests), out
                )
                if rc != 0:
                    red[True] = f"the frontend changed-test baseline failed (rc {rc})"
            # a red baseline skips only the mutations of its own language
            ledger.skipped.extend(
                (m, red[f]) for (m, _), f in zip(valid, is_front, strict=True) if f in red
            )
            if red and all(f in red for f in is_front):
                return
            timed = [s for s in (baseline_s, frontend_s) if s is not None]
            per_mutation = max(budget, 2 * max(timed)) if timed else budget
            ledger.baseline_s = max(timed) if timed else None
            ledger.mutation_timeout_s = per_mutation
            self._set_watchdog_floor(
                story_id,
                sum(timed)
                + len(valid) * per_mutation
                + REVIEW_WATCHDOG_MARGIN_S,
            )
            for (mutation, data), tests, front in zip(valid, selected, is_front, strict=True):
                if front in red:
                    continue
                related: list[str] = []
                if front:
                    related = review_evidence.related_frontend_tests(
                        mutation.path, ledger.frontend_tests, worktree
                    )
                    if not related:
                        ledger.skipped.append((mutation, "no frontend test files to run"))
                        continue
                if executor is not None and executor.is_pod and executor.pod_name is None:
                    # a mutation timeout deleted the pod: a fresh one is unsynced
                    executor.prepare()
                    executor.sync_workspace(worktree)
                    force_install = ledger.frontend_lock_changed
                    bus.publish(
                        "story_log",
                        {
                            "story_id": story_id,
                            "text": (
                                "[code-review] pod replaced after mutation timeout; "
                                "re-synced\n"
                            ),
                        },
                    )
                if front:
                    command = review_evidence.frontend_command(related, force_install)
                    force_install = False
                else:
                    command = review_evidence.scope_command(
                        test_command, tests or untargeted
                    )
                rc, out = run_mutation(mutation, data, command, per_mutation)
                # the memory watcher killed a runaway process: the mutant counts as killed
                capped = bool(executor is not None and getattr(executor, "memcap_hit", False))
                ledger.mutations.append(
                    review_evidence.MutationRun(
                        mutation,
                        review_evidence.KILLED if capped else review_evidence.mutation_status(rc),
                        rc,
                        command,
                        out,
                        "memory cap" if capped else "",
                        mutation.generated,
                    )
                )
        finally:
            if scratch is not None:
                try:
                    workspaces._git(worktree, "worktree", "remove", "--force", str(scratch))
                except workspaces.WorkspaceError:
                    pass
                shutil.rmtree(scratch, ignore_errors=True)
                with contextlib.suppress(workspaces.WorkspaceError):
                    workspaces._git(worktree, "worktree", "prune")

    def _maybe_auto_code_gate(
        self, story_id: str, review: str, verdict: str | None
    ) -> None:
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if (
                story is None
                or story.status != StoryStatus.HUMAN_REVIEW
                or not story.base_ref
                or (story.gate_code or StoryGate.HUMAN) != StoryGate.AUTO
            ):
                return
            project = _gate_project(db, story)
            project_root = _story_project_root_for_diff(db, story)
            diff_text = (
                workspaces.diff(project_root, story_id, story.base_ref, max_chars=None)
                if project_root
                else ""
            )
            try:
                verify = json.loads(story.verify_result) if story.verify_result else None
            except (TypeError, ValueError):
                verify = None
            checks = evaluate_code_gate(
                ai_verdict=verdict,
                verify=verify,
                diff_text=diff_text,
                human_rejected=bool(story.human_rejected),
                protected_globs=project.protected_globs if project else None,
                frozen_globs=project.frozen_globs if project else None,
                auto_max_diff_lines=(
                    project.auto_max_diff_lines
                    if project is not None and project.auto_max_diff_lines is not None
                    else 400
                ),
                scope_verdict=story.scope_verdict,
            )
            if not _evaluate_and_record(db, story, "code", checks):
                return
            from fastapi import HTTPException

            from .routers.stories import _land_executed_story  # noqa: PLC0415

            prev = story.status
            story.approved_by = "auto (gate)"
            try:
                _land_executed_story(
                    self.engine, None, db, story, prev, "auto (gate)",
                    actor=gate_decisions.AUTO,
                )  # fmt: skip
            except HTTPException as e:
                if str(e.detail).startswith("landing paused"):
                    story.approved_by = None
                    db.add(story)
                # a failed land (merge conflict, push error) already parked
                # or failed the story with the reason; surface it as a note too
                record_event(
                    db,
                    story_id,
                    "note",
                    {
                        "reason": f"auto code gate land failed: {e.detail}",
                        "by": "fubala",
                    },
                )
                db.commit()

    async def _run_ai_review(self, story_id: str) -> None:
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None or story.status != StoryStatus.AI_REVIEW or not story.spec:
                return
            # deterministic gate first: an incomplete, truncated or
            # placeholder-only spec is rejected locally, before any LLM call.
            # Synthesising the review and falling through to the ordinary
            # rejected branch means a reject cap counts it automatically.
            preflight = _spec_preflight(story.spec, story.kind or StoryKind.CODE)
            # captured while the session is open: detached Story attributes
            # must not be read after the session closes
            story_acceptance = story.acceptance
            if preflight is not None:
                review = f"VERDICT: REJECTED - {preflight}"
                verdict, reason = "rejected", preflight
                system_prompt = user_prompt = model = None
            else:
                system_prompt = effective_prompt(self.engine, "ai_reviewer_prompt")
                feedback = self._reject_feedback(db, story_id)
                human_reasons = [f.reason for f in feedback if f.source == "operator"]
                user_prompt = _build_review_prompt(story, human_reasons)
                model = story.model
                review = ""
                verdict = reason = None

        review_effort: str | None = None
        cli_target = None
        if model is not None:
            # the reviewer has its own model and effort settings; empty = the
            # story's model / no flag
            review_settings = load_settings(self.engine)
            model, phase_error = self._phase_model(review_settings, "review_model", model)
            if phase_error is not None or model is None:
                self._fail(story_id, phase_error or "review_model: no model")
                return
            review_effort = self._cli_effort(model, review_settings.get("review_effort"))
            bus.publish(
                "story_log",
                {"story_id": story_id, "text": f"[ai-review] using model {model}\n"},
            )
            # a CLI model in pod mode reviews in the run's pod, and records the
            # phase only once the gate passed
            if self._pod_mode():
                cli_target = self._claude_code_target(model)
            if cli_target is None:
                self._record_phase(story_id, "ai_review", model, review_effort)

        if model is not None:
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ]
            if cli_target is not None:
                review = await self._pod_ai_review(
                    story_id, cli_target, messages, model, review_effort
                )
                if review is None:
                    return
            else:
                parts: list[str] = []
                async for event in self._stream(model, messages, story_id, review_effort):
                    if isinstance(event, Delta):
                        parts.append(event.text)
                review = "".join(parts)
            verdict, reason = parse_verdict(review)
            # per-AC coverage: an explicitly uncovered criterion overrides
            # even an approving verdict. A reply with no coverage block at
            # all falls back to the verdict line, which keeps the spec review
            # fail-open (pinned by tests/test_stories.py).
            n_acs = len(_split_acceptance(story_acceptance))
            if n_acs and verdict == "approved":
                uncovered = _uncovered_ac(review, n_acs)
                if uncovered is not None:
                    verdict, reason = "rejected", uncovered
        if (
            verdict == "approved"
            and load_settings(self.engine)["auto_approve_after_ai_review"]
            and self._story_kind(story_id) != StoryKind.CODE
        ):
            # operator opted out of the human gate for AI-approved specs
            self._reset_spec_rejects(story_id)
            self._finish(
                story_id,
                StoryStatus.DONE,
                StoryStatus.AI_REVIEW,
                ai_review=review,
                ai_verdict=verdict,
                approved_by="auto (ai-approved)",
                spec_review=True,
            )
            return
        if verdict == "rejected":
            # AI rejection mirrors human rejection: back to queued, reason
            # feeds the next spec run — but bounded: after spec_reject_limit
            # consecutive rejections the story parks at the human gate so a
            # disagreeing writer/reviewer pair cannot loop forever.
            #
            # An AUTO spec gate short-circuits that loop: the review verdict
            # is itself a machine check (`ai_spec_review_approved`), so a
            # rejection is a failed check and the gate contract applies —
            # park at the human spec gate naming it, never re-queue. Without
            # this the check could never fail (it only ran on approvals) and
            # a rejected auto story would silently lose the human gate.
            gate_held = False
            with session_scope(self.engine) as db:
                story = db.get(Story, story_id)
                if (
                    story is not None
                    and story.status == StoryStatus.AI_REVIEW
                    and (story.gate_spec or StoryGate.HUMAN) == StoryGate.AUTO
                ):
                    checks = evaluate_spec_gate(
                        ai_verdict=verdict,
                        human_rejected=bool(story.human_rejected),
                    )
                    gate_held = not _evaluate_and_record(db, story, "spec", checks)
            if gate_held:
                self._finish(
                    story_id,
                    StoryStatus.HUMAN_REVIEW,
                    StoryStatus.AI_REVIEW,
                    ai_review=review,
                    ai_verdict=verdict,
                    reason=reason,
                    spec_review=True,
                )
                return
            limit = int(load_settings(self.engine).get("spec_reject_limit") or 0)
            rejects = self._bump_spec_rejects(story_id)
            note_reason = reason or "rejected by AI reviewer"
            if limit and rejects >= limit:
                self._finish(
                    story_id,
                    StoryStatus.HUMAN_REVIEW,
                    StoryStatus.AI_REVIEW,
                    ai_review=review,
                    ai_verdict=verdict,
                    reason=reason,
                    spec_review=True,
                )
                with session_scope(self.engine) as db:
                    record_event(
                        db,
                        story_id,
                        "note",
                        {
                            "reason": (
                                f"spec rejected {rejects} times by AI review: "
                                f"{note_reason}"
                            ),
                            "by": "ai-reviewer",
                        },
                    )
                return
            self._finish(
                story_id,
                StoryStatus.QUEUED,
                StoryStatus.AI_REVIEW,
                ai_review=review,
                ai_verdict=verdict,
                reason=reason,
                spec_review=True,
            )
            with session_scope(self.engine) as db:
                record_event(
                    db,
                    story_id,
                    "note",
                    {"reason": note_reason, "by": "ai-reviewer"},
                )
            return
        # any approval (auto or gated) resets the consecutive-reject counter
        self._reset_spec_rejects(story_id)
        # ---- spec gate auto -------------------------------------------
        # An approving AI review would park the story at the human gate;
        # with gate_spec == "auto" the machine checks decide instead. All
        # green -> the exact path a human approve takes (spec_approved,
        # rejects reset, EXECUTING). Any fail -> stay at the human gate with
        # the failed checks named in a note.
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if (
                story is not None
                and story.status == StoryStatus.AI_REVIEW
                and (story.gate_spec or StoryGate.HUMAN) == StoryGate.AUTO
            ):
                checks = evaluate_spec_gate(
                    ai_verdict=verdict if verdict is not None else "approved",
                    human_rejected=bool(story.human_rejected),
                )
                if _evaluate_and_record(db, story, "spec", checks):
                    _apply_spec_budget(db, story, None, "auto (gate)")
                    story.spec_rejects = 0
                    record_event(db, story.id, "spec_approved", {"by": "auto (gate)"})
                    gate_decisions.record(
                        db, story.id, "approve", "spec", "auto (gate)", gate_decisions.AUTO
                    )
                    prev = story.status
                    story.status = StoryStatus.EXECUTING
                    story.approved_by = "auto (gate)"
                    story.updated_at = utcnow()
                    db.add(story)
                    record_event(
                        db,
                        story.id,
                        "status",
                        {
                            "from": prev,
                            "to": story.status,
                            "approved_by": "auto (gate)",
                            "execute": True,
                        },
                    )
                    payload = story_payload(story)
                    db.commit()
                    bus.publish("story", {"story": payload})
                    return
        self._finish(
            story_id,
            StoryStatus.HUMAN_REVIEW,
            StoryStatus.AI_REVIEW,
            ai_review=review,
            # spec review stays fail-open: no verdict is still an approval
            # candidate (pinned by tests/test_stories.py:132)
            ai_verdict=verdict if verdict is not None else "approved",
            reason=reason,
            spec_review=True,
        )

    async def _pod_ai_review(
        self, story_id, target, messages, model, effort
    ) -> str | None:
        """The spec review of a CLI model in pod mode: one session without
        tools in the run's pod, on the project root. None = the story failed."""
        settings = load_settings(self.engine)
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            project_id = story.project_id if story is not None else None
        root = self._project_roots(project_id)[0] or settings.get("project_root")
        if not root:  # waiting cannot fix this
            self._fail_infrastructure(
                story_id, "run_executor=pod needs a project root for the AI review"
            )
            return None
        timeout = float(settings.get("review_session_timeout_seconds") or 900)
        async with self._model_slot(story_id):
            await self._ensure_review_pod(story_id, settings)
            self._record_phase(story_id, "ai_review", model, effort)
            turn = await self._review_pod_session(
                story_id, target, messages, Path(root), cli_tools="",
                max_turns=None, timeout=timeout, effort=effort,
            )
        if turn.timed_out:  # an empty review would count as approved
            raise GatewayError(
                f"[{target[0].provider.id}] claude CLI timed out after {timeout:.0f}s"
            )
        return turn.text

    def _story_kind(self, story_id: str) -> str:
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            return (story.kind if story else None) or StoryKind.CODE

    def _bump_spec_rejects(self, story_id: str) -> int:
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None:
                return 0
            story.spec_rejects = (story.spec_rejects or 0) + 1
            story.updated_at = utcnow()
            db.add(story)
            return story.spec_rejects

    def _reset_spec_rejects(self, story_id: str) -> None:
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None or not story.spec_rejects:
                return
            story.spec_rejects = 0
            story.updated_at = utcnow()
            db.add(story)

    def _append_spec_history(
        self, db: Session, story: Story, verdict: str, reason: str | None
    ) -> None:
        """One {version, verdict, reason, timestamp} row per reviewed spec
        version; called from inside the _finish session."""
        try:
            history = json.loads(story.spec_history or "[]")
        except ValueError:
            history = []
        history.append(
            {
                "version": story.spec_version,
                "verdict": verdict,
                "reason": reason,
                "timestamp": utcnow().isoformat(),
            }
        )
        story.spec_history = json.dumps(history)

    def _stream(
        self,
        model: str,
        messages: list[dict[str, str]],
        story_id: str,
        effort: str | None = None,
        max_output_tokens: int | None = None,
    ) -> AsyncIterator[StreamEvent]:
        # effort only reaches the gateway when set (claude_code targets), so
        # gateways without the parameter never see the kwarg
        extra: dict[str, Any] = {"effort": effort} if effort is not None else {}
        if max_output_tokens is not None:
            extra["max_output_tokens"] = max_output_tokens

        async def gen() -> AsyncIterator[StreamEvent]:
            # every reviewer call (AI review, code review chunks, reasons
            # judgement, verdict retry) holds a model slot for its stream only
            async with self._model_slot(story_id):
                async for event in self.gateway.stream_chat(
                    model=model, messages=messages, **extra
                ):
                    if isinstance(event, Delta):
                        bus.publish(
                            "story_log", {"story_id": story_id, "text": event.text}
                        )
                    yield event

        return gen()

    def _finish(
        self,
        story_id: str,
        status: str,
        entry_statuses: tuple[str, ...] | str,
        *,
        spec: str | None = None,
        ai_review: str | None = None,
        ai_verdict: str | None = None,
        approved_by: str | None = None,
        error: str | None = None,
        verify_result: str | None = None,
        reason: str | None = None,
        spec_review: bool = False,
        provider: dict | None = None,
        fail_kind: str | None = None,
        fail_tokens: int | None = None,
    ) -> str | None:
        """Returns the status actually set, None when nothing changed. FAILED
        becomes human_review when the story holds unmerged work."""
        if isinstance(entry_statuses, str):
            entry_statuses = (entry_statuses,)
        if status != StoryStatus.QUEUED:
            self._devnode_wait_drop(story_id)
        unmerged: bool | None = None
        if status == StoryStatus.FAILED:
            with session_scope(self.engine) as db:
                story = db.get(Story, story_id)
                if story is None or story.status not in entry_statuses:
                    return None
                unmerged = finish.unmerged_work(db, story)
        with session_scope(self.engine) as db:
            story = db.get(Story, story_id)
            if story is None or story.status not in entry_statuses:
                return None
            prev = story.status
            if status in finish.FINAL:
                if not finish.set_final(db, story, status, unmerged=unmerged):
                    if status != StoryStatus.FAILED:
                        return None
                    status = StoryStatus.HUMAN_REVIEW
                    story.status = status
                    error = f"{finish.UNMERGED_FAILED}{error}"
            else:
                story.status = status
            story.error = error
            if fail_kind is not None:
                story.fail_kind = fail_kind
            if fail_kind == "deliberate":
                story.deliberate_fail_count = (story.deliberate_fail_count or 0) + 1
                story.last_fail_tokens = fail_tokens
            if status == StoryStatus.QUEUED:
                # re-entering the queue restarts the fairness clock
                story.queued_at = utcnow()
            if verify_result is not None:
                story.verify_result = verify_result
            if spec is not None:
                # single choke point for every persisted deliverable: no
                # provider placeholder line ('[System: …]') may ever be stored
                story.spec = strip_placeholders(spec)
                story.spec_version += 1
            if ai_review is not None:
                story.ai_review = strip_placeholders(ai_review)
                story.ai_verdict = ai_verdict
                # verdict history: one row per reviewed spec version. The
                # reason rides along in ai_review_reason via _finish callers
                # that have one (the AI-review stages).
                if spec_review:
                    # spec_history holds SPEC-review verdicts only; the code
                    # review shares _finish but must never add a row
                    self._append_spec_history(db, story, ai_verdict or "approved", reason)
            if approved_by is not None:
                # only auto_approve_after_ai_review passes it
                story.approved_by = approved_by
                gate_decisions.record(
                    db, story_id, "approve", "spec", approved_by, gate_decisions.AUTO
                )
            story.updated_at = utcnow()
            db.add(story)
            if spec is not None:
                record_event(db, story_id, "spec", {"version": story.spec_version})
            if ai_review is not None:
                record_event(db, story_id, "ai_review", {"verdict": ai_verdict})
            status_data = {"from": prev, "to": status, "error": error}
            if provider:
                status_data["provider"] = provider
            record_event(db, story_id, "status", status_data)
            payload = story_payload(story)
        bus.publish("story", {"story": payload})
        return status

    def _reject_feedback(self, db, story_id: str) -> list[RejectFeedback]:
        """Structured reject feedback for the next spec round.

        Two labelled sources:
        - operator reasons: every note with by != 'ai-reviewer' since the
          last human spec approval, verbatim, deduplicated, in order. These
          persist across an AI approval — only a human approving the spec
          (or re-spec) clears them.
        - AI reasons: only the LATEST ai-reviewer note, so the writer fixes
          the current objection instead of re-litigating stale ones.

        Falls back to the newest operator-authored StoryNote (as_feedback on
        POST /notes) when no note events exist."""
        # the cut-off: a human approving the spec closes that revision's
        # feedback loop — everything before the latest spec_approved marker
        # belongs to a spec nobody is revising anymore
        marker = db.exec(
            select(StoryEvent.id)
            .where(StoryEvent.story_id == story_id, StoryEvent.kind == "spec_approved")
            .order_by(StoryEvent.id.desc())
        ).first()
        since = marker or 0
        operator_reasons: list[str] = []
        ai_reason: str | None = None
        for event in db.exec(
            select(StoryEvent)
            .where(
                StoryEvent.story_id == story_id,
                StoryEvent.kind == "note",
                StoryEvent.id > since,
            )
            .order_by(StoryEvent.id)
        ).all():
            try:
                data = json.loads(event.data)
            except ValueError:
                continue
            reason = data.get("reason")
            if not reason or data.get("feedback") is False:
                # "feedback": False marks operator bookkeeping (re-spec,
                # retry, lease releases): an audit trail, never a gripe the
                # spec writer could act on
                continue
            if data.get("by") == "ai-reviewer":
                if "kind" in data:
                    continue  # diagnostic note, not an objection
                # the parked note carries a bookkeeping prefix, not a fresh
                # objection — the latest raw rejection is what matters
                if reason.startswith("spec rejected ") and " times by AI review: " in reason:
                    reason = reason.split(" times by AI review: ", 1)[1]
                ai_reason = reason
                continue
            if not _is_human_reject_note(data):
                continue  # pipeline diagnostics, not operator feedback
            if reason not in operator_reasons:
                operator_reasons.append(reason)
        if not operator_reasons and ai_reason is None:
            # operator feedback can also arrive as a plain note (as_feedback
            # on POST /notes): fall back to the newest note authored by the
            # operator ("local") — never agent STATE logs, which would drown
            # the prompt
            note = db.exec(
                select(StoryNote)
                .where(StoryNote.story_id == story_id, StoryNote.author == "local")
                .order_by(StoryNote.id.desc())
            ).first()
            if note is not None:
                operator_reasons.append(note.body)
        out: list[RejectFeedback] = [
            RejectFeedback(reason=r, source="operator") for r in operator_reasons
        ]
        if ai_reason is not None:
            out.append(RejectFeedback(reason=ai_reason, source="ai"))
        return out


def _labels(feedback: list[RejectFeedback]) -> list[tuple[RejectFeedback, str]]:
    """(entry, label) pairs: 'operator' for human reasons, 'AI review' for
    the latest AI objection — the labels rendered into the spec prompt."""
    return [(item, "AI review" if item.source == "ai" else "operator") for item in feedback]


_PREP_DESIGN_LINE = (
    "Put the full design in the spec text itself. Never promise or name a repo "
    "file to write (such as a design doc): a prep story never executes. "
    "Children read the design through story:<this story id>, which Fubala adds "
    "to their refs."
)


def _kind_line(
    kind: str, story_id: str | None = None, *, children_block: bool = False
) -> str | None:
    """One line telling the writer/reviewer what the deliverable is for a
    non-code story; None for code (byte-for-byte unchanged prompt)."""
    if kind == StoryKind.INFO:
        return (
            "## Story kind: info\n"
            "The deliverable is the document itself — no code will be executed. "
            "Write the spec as the finished artifact the human approves."
        )
    if kind == StoryKind.PREP and children_block:
        return (
            "## Story kind: prep\n"
            "The deliverable is child stories. You cannot create them yourself: end "
            "your spec with ONE fenced block whose info string is "
            f"{prep_children.FENCE} holding a JSON array, and Fubala creates them "
            "from it. Each entry is an object with the keys title, description, "
            "acceptance, kind (code|info|prep) and depends_on, and no other key "
            "(project, epic, id, status and so on are set by Fubala and make the "
            f"entry be refused). At most {prep_children.MAX_CHILDREN} entries. "
            "Fubala adds this story's id to every depends_on. A depends_on entry may "
            "name an EARLIER entry of the same block by its exact title or by #N "
            "(its 1-based position in the block, e.g. \"#2\"); later entries cannot "
            "be referenced. Children already "
            "listed under ## Child stories in the rejected spec must not be repeated. "
            f"{_PREP_DESIGN_LINE}"
        )
    if kind == StoryKind.PREP:
        return (
            "## Story kind: prep\n"
            "The deliverable is child stories: create each one with the "
            "create_story tool, with depends_on including "
            f"{story_id or '<this story id>'} (this story's id). Do not "
            "re-create children that already exist (check with list_stories). "
            "This story cannot be approved until at least one child links back. "
            f"{_PREP_DESIGN_LINE}"
        )
    return None


def _story_as_filed_section(title: str, description: str, acceptance: str) -> str:
    """The story's current title, description and acceptance for the coder."""
    return "\n".join(
        [
            "## Story as filed (the spec wins on conflict)",
            "### Title",
            (title or "").strip() or "(none provided)",
            "### Description",
            (description or "").strip() or "(none provided)",
            "### Acceptance criteria",
            (acceptance or "").strip() or "(none provided)",
        ]
    )


def _resumed_section(diff_stat: str | None, transcript: str | None, headless: bool) -> str:
    """The prompt section for a stage resumed after a server restart."""
    parts = [
        "## Resumed after restart",
        "The previous run of this stage was interrupted by a server restart; "
        "the round restarts.",
    ]
    if diff_stat is not None:
        stat = diff_stat.strip() or "(no changes)"
        parts.append("### Diff stat of the worktree so far\n" + stat)
    if headless:
        parts.append(
            "### End of the last kept transcript\n" + transcript
            if transcript
            else "no transcript kept"
        )
    return "\n\n".join(parts)


def _build_user_prompt(
    story: Story,
    feedback: list[str],
    last_spec: str | None = None,
    *,
    children_block: bool = False,
) -> str:
    lines = [
        "=== SPEC REQUEST ===",
        f"# Story: {story.title}",
        "## Description",
        story.description.strip() or "(none provided)",
        "## Acceptance criteria",
        story.acceptance.strip() or "(none provided)",
        "## Model that will implement this",
        story.model,
    ]
    kind_line = _kind_line(
        story.kind or StoryKind.CODE, story.id, children_block=children_block
    )
    if kind_line:
        lines.append(kind_line)
    if feedback:
        lines.append("## Feedback from previous rejected attempt(s)")
        lines.extend(f"- {f}" for f in feedback)
    if last_spec and feedback:
        # revise, don't restart: the previous spec was rejected, so improve it
        # in place instead of writing a fresh one from scratch. Without
        # feedback (e.g. a retry after an infra failure) nothing was rejected.
        lines.append(
            "## Rejected spec to revise\n"
            "The spec below was rejected. Revise it: address every item in the "
            "feedback above, and keep the parts that were not criticised.\n\n"
            f"{last_spec.strip()}"
        )
    return "\n".join(lines)


def _build_review_prompt(
    story: Story, human_reasons: list[str] | None = None
) -> str:
    acs = _split_acceptance(story.acceptance)
    lines = [
        "=== AI REVIEW REQUEST ===",
        f"# Story: {story.title}",
        "## Description",
        story.description.strip() or "(none provided)",
    ]
    if acs:
        numbered = "\n".join(
            f"{i}. {_strip_ac_number(ac)}" for i, ac in enumerate(acs, 1)
        )
        lines.append("## Acceptance criteria")
        lines.append(numbered)
        lines.append(
            "## Coverage report (required)\n"
            "Your review must end with one line per acceptance criterion, "
            "exactly:\n"
            "    AC <n>: COVERED — <where the spec covers it>\n"
            "    AC <n>: NOT COVERED — <what is missing>\n"
            "Then the verdict line, as the last line of all."
        )
    else:
        lines.append("## Acceptance criteria")
        lines.append("(none provided)")
    lines += [
        "## Spec to review (v" + str(story.spec_version) + ")",
        story.spec or "(no spec)",
    ]
    kind_line = _kind_line(story.kind or StoryKind.CODE, story.id)
    if kind_line:
        # same line the spec writer saw, so the reviewer judges the right
        # artifact: a document (info) or a set of child stories (prep) —
        # never "where is the code?"
        lines.append(kind_line)
    if human_reasons:
        # reviewer accountability: the operator rejected a previous spec for
        # these reasons; a revised spec that ignores any of them is not done
        lines.append("## Operator reasons the revised spec must address")
        lines.append(
            "The operator rejected an earlier spec for the reasons below. "
            "Check that the current spec addresses each one; if any reason is "
            "not addressed, reply with VERDICT: REJECTED."
        )
        lines.extend(f"- the spec must address: {r}" for r in human_reasons)
    return "\n".join(lines)
