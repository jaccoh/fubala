"""Merge train: batch a project's gate-approved stories into one PR.

A project with ``merge_train`` on (push delivery, full pr_* wiring) never
opens a story PR again. Instead:

  join    — ``_approve_push`` pushes ``fubala/<story>`` and drops the story
            into the project's current *forming* batch (no PR).
  flush   — the scheduler tick flushes a forming batch once
            ``train_window_s`` elapsed since the batch was created or the
            member count reached ``train_max``: branch ``train/<batch_id>``
            off the base, merge every member branch in gate order, push it,
            open ONE pull request. A member that conflicts is dropped and
            bounced to the human gate with the conflicted files.
  judge   — the poller judges the BATCH, never the member's own PR fields:
            refresh the branch head from the remote, read CI only from that
            head. First red on it consumes exactly one flake re-run
            (``pr.update_branch``); a second red bisects the batch into two
            child batches; a 1-member batch bounces its story to the coder
            with the CI failure. A merged batch PR lands every member whose
            branch is an ancestor of main.

Everything is resumable: the batch row (state, pr_index, head_sha, red_runs)
is the whole truth, so a crash between the push and the PR create simply
re-creates the PR on the next tick.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlmodel import Session, select

from . import (
    finish,
    forge_errors,
    gate_decisions,
    promote,
    review_trigger,
    unblock,
    workspaces,
)
from .events import bus
from .forge import ForgeUnsupported, forge_for, latest_context_states, touches_ci_paths
from .guardrails import redact_output, redact_secrets
from .models import (
    Project,
    ProjectDelivery,
    Story,
    StoryEvent,
    StoryNote,
    StoryStatus,
    TrainBatch,
    TrainBatchState,
    utcnow,
)
from .schemas import as_utc_iso
from .target_branch import story_target_branch

log = logging.getLogger(__name__)

# One lock for the train: the scheduler tick holds it per project and every
# operator function (pause, rerun, bounce, land-now, force-merge) holds it for
# its whole read-decide-write, so a route never interleaves with a tick that
# is flushing or judging the same batch. Re-entrant: operators call helpers
# that are also used by the tick.
_TRAIN_LOCK = threading.RLock()
_MERGE_FAIL_LOGGED: set[tuple[str, str]] = set()

# The batch branch namespace. Never collides with fubala/<story> because the
# batch id is a hex uuid and story ids are hex uuids too — the prefix is the
# discriminator.
TRAIN_PREFIX = "train"
DEFAULT_WINDOW_S = 300
DEFAULT_MAX = 6

# Tests hold a forming batch open with this FLAG until every intended member
# has joined, so batch formation never touches the wall clock (the load
# reproductions behind the last reject: a 1 s window under `-n 8` let the
# batch depart before the later members joined, splitting it). A flag, not a
# timer: nothing about formation can race a loaded node. Production never
# sets it — the window alone governs — and the TRAIN_MAX_HOLD_S bound below
# still overrides it, so even a forgotten flag cannot stall a train forever.
TRAIN_HOLD_FORMING = False

# How long a red re-run's note is remembered for de-duplication: the note is
# written once per red (keyed on the batch state), never per poll.
_RE_RUN_NOTE = "merge train: batch re-run after a red (possible flake)"

# A merged batch PR whose members are NOT (yet) in main. The merge verdict
# and the fetch of main are two observations that can legitimately disagree
# for a moment (the merge commit is landing on the remote while our fetch
# already answered), so a single "not in main" reading is never a verdict:
# it only counts after it has persisted this long — the same dwell shape the
# land poller uses for merge conflicts (_LAND_CONFLICT in runner.py).
_LAND_MISSING = "batch_merge_pending"
LAND_MISSING_MIN_DWELL = float(
    os.environ.get("FUBALA_TRAIN_LAND_MISSING_MIN_DWELL", "20.0")
)


def _missing_since(land_state: str | None) -> datetime | None:
    """When the current run of `not in main` observations started.

    land_state holds "<_LAND_MISSING>:<ISO-8601 UTC timestamp>" so the dwell
    survives a restart (all state lives on the row). None = not dwelling."""
    if not land_state or not land_state.startswith(_LAND_MISSING):
        return None
    stamp = land_state[len(_LAND_MISSING) :].lstrip(":")
    try:
        seen = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=UTC)  # SQLite round trips lose tzinfo
    return seen


def _as_utc(value: datetime | None) -> datetime | None:
    """Normalize a datetime read back from SQLite (naive = UTC)."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def train_now() -> datetime:
    """Injectable clock for the flush window (tests monkeypatch this)."""
    return utcnow()


# While a batch's CI runs on the shared node, two bounds apply to a pending CI:
# pipeline verifies wait up to TRAIN_CI_HOLD_CAP_S, story pickups only up to the
# shorter TRAIN_CI_PICKUP_HOLD_S. A CI that never reports lifts each hold after
# its bound.
TRAIN_CI_HOLD_CAP_S = 1800
TRAIN_CI_PICKUP_HOLD_S = 300


def _lane(project: Project, batch: TrainBatch) -> str:
    """The branch a batch targets: at most one batch per lane is OPEN."""
    return batch.target_branch or project.pr_base_branch or "main"


def _pending_ci_batches(
    db: Session, *, base_only: bool = False
) -> list[tuple[TrainBatch, float]]:
    """OPEN, pending-CI batches of train-ready projects with their age in s.

    `base_only` keeps just the batches for the project's base branch."""
    out: list[tuple[TrainBatch, float]] = []
    rows = db.exec(
        select(TrainBatch)
        .where(
            TrainBatch.state == TrainBatchState.OPEN,
            TrainBatch.ci_status == "pending",
        )
        .order_by(TrainBatch.created_at)
    ).all()
    for batch in rows:
        project = db.get(Project, batch.project_id)
        if project is None or not project.merge_train or not train_ready(project):
            continue
        if base_only and _lane(project, batch) != (project.pr_base_branch or "main"):
            continue
        created = _as_utc(batch.created_at)
        age = (train_now() - created).total_seconds() if created else 0.0
        out.append((batch, age))
    return out


def train_ci_hold(db: Session) -> TrainBatch | None:
    """The oldest batch whose CI is pending inside the cap, else None."""
    for batch, age in _pending_ci_batches(db):
        if age < TRAIN_CI_HOLD_CAP_S:
            return batch
    return None


def train_ci_pickup_hold(db: Session) -> TrainBatch | None:
    """The oldest base-branch batch whose CI is pending inside the short
    pickup bound."""
    for batch, age in _pending_ci_batches(db, base_only=True):
        if age < TRAIN_CI_PICKUP_HOLD_S:
            return batch
    return None


def train_ci_hold_expired(
    db: Session, cap_s: float = TRAIN_CI_HOLD_CAP_S
) -> list[TrainBatch]:
    """Pending base-branch batches past the cap (the pickup hold no longer
    covers them)."""
    return [b for b, age in _pending_ci_batches(db, base_only=True) if age >= cap_s]


# A CI pod that never came up is infrastructure, not a verdict on the code:
# the batch is retried unchanged after a backoff and never bisected.
INFRA_RETRY_BASE_S = 300
INFRA_RETRY_MAX_S = 1800
INFRA_RETRY_CAP = 3
INFRA_LOG_TAIL_CHARS = 4000
_INFRA_RE = re.compile(r"timeout waiting for (test|land) pod", re.IGNORECASE)
# the dev node had no room for the test pod; matched on output lines only
_NO_ROOM_RE = re.compile(r"no room on the dev node", re.IGNORECASE)
NO_ROOM_RETRY_S = 900
_HARD_INFRA_RE = re.compile(
    r"\d+/\d+ nodes are available|ImagePullBackOff|ErrImagePull|Evicted|OOMKilled"
)
_CONTAINER_STARTED_RE = re.compile(r"Container started")
_EXIT_CODE_RE = re.compile(r"Process completed with exit code (\d+)")
_HOUSEKEEPING_RE = re.compile(
    r"Container started|KEEPING the failed pod|Process completed with exit code"
    r"|Cleaning up container|^\W*Job failed|^\W*job '.*' failed|kubelet",
    re.IGNORECASE,
)
_PATH_LINE_RE = re.compile(r"([\w./-]+\.\w+):\d+:\d+")
CODE_FAILURE_TAIL_LINES = 15
_PYTEST_FAILED_LINE_RE = re.compile(r"^[ \t]*(?:\S+Z[ \t]+)?FAILED (.+)$", re.MULTILINE)
_PYTEST_FAILED_COUNT_RE = re.compile(r"(?<![\w.])(\d+) failed\b")
PYTEST_FAILED_IDS_MAX = 50


def _pytest_failures(text: str) -> list[str] | None:
    """Failing pytest test ids in a CI log: a list of ids, [] when only a
    "N failed" count (N > 0) was found, None when there is no pytest failure.

    Collection errors ("N error") are deliberately not a failure here."""
    ids: list[str] = []
    for m in _PYTEST_FAILED_LINE_RE.finditer(text):
        node = m.group(1).split(" - ", 1)[0].strip()
        if node and node not in ids:
            ids.append(node)
    if ids:
        return ids[:PYTEST_FAILED_IDS_MAX]
    if any(int(m.group(1)) > 0 for m in _PYTEST_FAILED_COUNT_RE.finditer(text)):
        return []
    return None


_XTRACE_LINE_RE = re.compile(r"^\s*(?:\S+Z\s+)?\++ ")
_ECHO_WORD_RE = re.compile(r"\becho\b", re.IGNORECASE)


def _output_lines(text: str) -> str:
    """`text` without xtrace lines (optional timestamp, then `+ `) and lines
    that contain the word echo: what is left is what the job actually printed."""
    return "\n".join(
        ln
        for ln in text.splitlines()
        if not _XTRACE_LINE_RE.match(ln) and not _ECHO_WORD_RE.search(ln)
    )


def _classify_ci_failure(failure: str, logs: str) -> str:
    """'pytest', 'infra', 'code' or 'unknown' from the failure text and job log.

    Order: a pytest failure; a hard infra phrase (scheduling, image pull,
    eviction); the runner's timeout or no-room phrase on an OUTPUT line (xtrace lines and
    lines containing the word echo are dropped first, so a script that merely
    echoes the phrase does not count); a started container that exited
    non-zero is a code failure; otherwise unknown."""
    if _pytest_failures(logs) is not None:
        return "pytest"
    text = f"{failure}\n{logs}"
    if _HARD_INFRA_RE.search(text):
        return "infra"
    printed = _output_lines(text)
    if _INFRA_RE.search(printed) or _NO_ROOM_RE.search(printed):
        return "infra"
    if _CONTAINER_STARTED_RE.search(logs) and any(
        int(m.group(1)) != 0 for m in _EXIT_CODE_RE.finditer(logs)
    ):
        return "code"
    return "unknown"


def _code_failure_lines(logs: str) -> list[str]:
    lines = [
        ln.strip()
        for ln in logs.splitlines()
        if ln.strip() and not _HOUSEKEEPING_RE.search(ln)
    ]
    return lines[-CODE_FAILURE_TAIL_LINES:]


def _code_failure_member(
    db: Session, project: Project, members: list[str], lines: list[str]
) -> str | None:
    """The one member whose commits touched the paths named in `lines`, or
    None when no path is named or the paths do not point at a single member."""
    paths = {m.group(1) for ln in lines for m in _PATH_LINE_RE.finditer(ln)}
    if not paths or not project.root:
        return None
    repo = workspaces._repo_root(project.root)
    owners: set[str] = set()
    for sid in members:
        story = db.get(Story, sid)
        if story is None or not story.base_ref:
            continue
        try:
            out = _git(
                repo, "diff", "--name-only", f"{story.base_ref}...fubala/{sid}"
            )
        except workspaces.WorkspaceError:
            continue
        touched = {ln.strip() for ln in out.splitlines()}
        if any(p in touched or p.lstrip("./") in touched for p in paths):
            owners.add(sid)
    return next(iter(owners)) if len(owners) == 1 else None


def _bounce_code_member(
    db: Session, project: Project, batch: TrainBatch, sid: str, message: str
) -> None:
    """Bounce one member for a CI code failure; the rest retry as a new batch."""
    members = json.loads(batch.story_ids or "[]")
    batch.state = TrainBatchState.RED
    batch.red_runs = batch.red_runs + 1
    db.add(batch)
    note = {
        "delivery": "push",
        "merge_train": True,
        "train_batch_id": batch.id,
        "pr_url": batch.pr_url,
        "reason": "CI code failure",
    }
    story = db.get(Story, sid)
    if story is not None:
        _bounce(db, story, message, note)
    rest = [m for m in members if m != sid]
    if rest:
        child = TrainBatch(
            project_id=project.id,
            state=TrainBatchState.FORMING,
            story_ids=json.dumps(rest),
            parent_batch_id=batch.id,
            target_branch=batch.target_branch,
            not_before=train_now(),
            infra_retries=batch.infra_retries,
        )
        db.add(child)
        db.flush()
        for m in rest:
            other = db.get(Story, m)
            if other is not None:
                other.train_batch_id = child.id
                db.add(other)
    db.commit()
    _retire(project, batch, "code failure, member bounced")


def _record_note(db: Session, story_id: str, data: dict[str, Any]) -> None:
    db.add(StoryEvent(story_id=story_id, kind="note", data=json.dumps(data)))


def _publish_story(db: Session, story: Story) -> None:
    """Commit + publish one story snapshot (commit first: the phantom-status
    rule from routers/stories._commit_and_publish)."""
    from .runner import story_payload

    story.updated_at = utcnow()
    db.add(story)
    db.commit()
    bus.publish("story", {"story": story_payload(story)})


# ---- project helpers -------------------------------------------------------


def train_enabled(project: Project) -> bool:
    return bool(project.merge_train)


def train_window_s(project: Project) -> int:
    # `or` would read an explicit 0 as "unset" (0 is falsy) — and 0 is a
    # meaningful setting: "depart as soon as the batch is quiet", which is
    # also the deterministic departure trigger the tests use.
    value = project.train_window_s
    return DEFAULT_WINDOW_S if value is None else int(value)


def train_max(project: Project) -> int:
    return int(project.train_max or DEFAULT_MAX)


def _pr_wiring_complete(project: Project) -> bool:
    """Push delivery (unset = merge) and all four pr_* fields set."""
    if (project.delivery or ProjectDelivery.MERGE) != ProjectDelivery.PUSH:
        return False
    return all(
        (
            project.pr_api_base,
            project.pr_repo,
            project.pr_base_branch,
            project.pr_token_file,
        )
    )


def train_ready(project: Project | None) -> bool:
    """Can this project run a train? Push delivery + the full pr_* wiring —
    the batch PR is an ordinary PR, so everything the story PR needed is
    still needed."""
    if project is None:
        return False
    try:
        if not forge_for(project).supports_train:
            return False
    except ForgeUnsupported:
        return False
    return _pr_wiring_complete(project)


def landing_tested(project: Project | None) -> bool:
    """Does the landing test the merged result before it reaches the target?
    True for push delivery with the full pr_* wiring (the PR's CI, on any
    forge); with the merge train on, the train must be able to run."""
    if project is None or not _pr_wiring_complete(project):
        return False
    if train_enabled(project):
        return train_ready(project)
    return True


# ---- join (called from _approve_push) --------------------------------------


def join(
    db: Session,
    project: Project,
    story: Story,
    prev: str,
    approved_by: str | None,
    pushed_sha: str,
) -> Story:
    """Put a gate-approved, already-pushed story on the project's train.

    The branch is on the remote (``workspaces.push`` ran in _approve_push);
    no PR is opened here. The story sits in LANDING until its batch lands.
    """
    # one writer at a time: a flush snapshot never misses a concurrent join
    with _TRAIN_LOCK:
        target = story_target_branch(db, story)
        batch = db.exec(
            select(TrainBatch).where(
                TrainBatch.project_id == project.id,
                TrainBatch.state == TrainBatchState.FORMING,
                TrainBatch.not_before == None,  # noqa: E711 — replacements are sealed
                TrainBatch.target_branch.is_(None)
                if target is None
                else TrainBatch.target_branch == target,
            )
        ).first()
        if batch is None:
            batch = TrainBatch(
                project_id=project.id, state=TrainBatchState.FORMING, target_branch=target
            )
            db.add(batch)
            db.flush()  # stamp batch.id before it is referenced
        members = json.loads(batch.story_ids or "[]")
        members.append(story.id)
        batch.story_ids = json.dumps(members)
        db.add(batch)

        story.train_batch_id = batch.id
        story.pushed_sha = pushed_sha or None
        story.land_state = None
        story.error = None
        story.status = StoryStatus.LANDING
        _record_note(
            db,
            story.id,
            {
                "delivery": "push",
                "merge_train": True,
                "train_batch_id": batch.id,
                "batch_members": len(members),
                "pushed_sha": pushed_sha or None,
                "approved_by": approved_by,
            },
        )
        from .runner import record_event

        record_event(
            db,
            story.id,
            "status",
            {
                "from": prev,
                "to": story.status,
                "approved_by": approved_by,
                "pushed": True,
                "pushed_sha": pushed_sha,
                "landing": True,
                "merge_train": True,
                "train_batch_id": batch.id,
            },
        )
        db.commit()
    return story


# ---- git plumbing for the batch branch -------------------------------------


def _batch_branch(batch_id: str) -> str:
    return f"{TRAIN_PREFIX}/{batch_id}"


def _retire(
    project: Project, batch: TrainBatch, reason: str, *, close: bool = True
) -> None:
    """Close a replaced or abandoned batch PR and delete its branch.

    Best effort and never raises: call it only after the state change that
    makes the batch obsolete is committed. A failure is logged and recorded
    as a note on the members."""
    try:
        token = forge_errors.read_token(project.pr_token_file or "")
        if close and batch.pr_index is not None:
            try:
                info = forge_for(project).get_pull(
                    project.pr_api_base, project.pr_repo, token, int(batch.pr_index)
                )
            except forge_errors.PullRequestError:
                info = {"state": "open"}
            if info.get("state") != "closed" and not info.get("merged"):
                try:
                    forge_for(project).close_pull(
                        project.pr_api_base,
                        project.pr_repo,
                        token,
                        int(batch.pr_index),
                    )
                except forge_errors.PullRequestError as e:
                    log.warning(
                        "retiring batch %s: closing PR #%s failed: %s",
                        batch.id,
                        batch.pr_index,
                        e,
                    )
        forge_for(project).delete_branch(
            project.pr_api_base, project.pr_repo, token, _batch_branch(batch.id)
        )
    except Exception as e:  # noqa: BLE001 — retiring must never sink the tick
        log.warning("retiring batch %s (%s) failed: %s", batch.id, reason, e)
        db = Session.object_session(batch)
        if db is None:
            return
        try:
            for sid in json.loads(batch.story_ids or "[]"):
                _record_note(
                    db,
                    sid,
                    {
                        "merge_train": True,
                        "train_batch_id": batch.id,
                        "feedback": False,
                        "reason": f"retiring batch {batch.id} ({reason}) failed: {e}",
                    },
                )
            db.commit()
        except Exception:  # noqa: BLE001
            log.exception("recording the retire failure for %s failed", batch.id)


def _batch_worktree(project_root: str, batch_id: str) -> Path:
    repo = workspaces._repo_root(project_root)
    return repo / workspaces.WORKTREE_DIR / f"{TRAIN_PREFIX}-{batch_id}"


def _git(repo: Path, *args: str) -> str:
    return workspaces._git(repo, *args)


def _conflict_files(wt: Path) -> list[str]:
    try:
        out = _git(wt, "diff", "--name-only", "--diff-filter=U")
    except workspaces.WorkspaceError:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def _abort_merge(wt: Path) -> None:
    try:
        _git(wt, "merge", "--abort")
    except workspaces.WorkspaceError:
        pass  # git refused to start the merge at all: nothing to undo


def _remove_worktree(project_root: str, wt: Path) -> None:
    try:
        repo = workspaces._repo_root(project_root)
        _git(repo, "worktree", "remove", "--force", str(wt))
    except workspaces.WorkspaceError as e:
        log.debug("removing batch worktree %s failed: %s", wt, e)


def _fetch_origin(project_root: str) -> None:
    repo = workspaces._repo_root(project_root)
    _git(repo, "fetch", "origin")


def _bounce(
    db: Session,
    story: Story,
    message: str,
    note: dict[str, Any],
) -> None:
    """Return a train member to the human gate (conflict / CI failure)."""
    from .runner import record_event

    prev = story.status
    story.status = StoryStatus.HUMAN_REVIEW
    story.error = message
    story.land_state = None
    # the member is out of the batch: its own PR fields describe the BATCH
    # PR, which no longer speaks for this story
    story.train_batch_id = None
    story.pr_index = None
    story.pr_url = None
    _record_note(db, story.id, note)
    record_event(
        db,
        story.id,
        "status",
        {
            "from": prev,
            "to": story.status,
            "landing": True,
            "merge_train": True,
            "error": message,
            **{k: v for k, v in note.items() if k not in ("reason", "feedback")},
        },
    )
    _publish_story(db, story)


def _fail_batch(
    db: Session, project: Project, batch: TrainBatch, reason: str, red_runs: int = 0
) -> None:
    """A batch that fails before it has a PR: record why, bounce its members."""
    batch.state = TrainBatchState.RED
    batch.error = reason
    batch.red_runs = red_runs
    members = json.loads(batch.story_ids or "[]")
    # cleared first: each bounce commits, and a red batch must not list members
    batch.story_ids = "[]"
    for sid in members:
        story = db.get(Story, sid)
        if (
            story is None
            or story.status != StoryStatus.LANDING
            or story.train_batch_id != batch.id
        ):
            continue
        _bounce(
            db,
            story,
            f"land failed: {reason}",
            {
                "delivery": "push",
                "merge_train": True,
                "train_batch_id": batch.id,
                "feedback": False,
                "reason": reason,
            },
        )
    db.add(batch)
    log.warning("train batch %s failed before a PR: %s", batch.id, reason)
    db.commit()


def _heal_orphans(db: Session, project: Project) -> None:
    """Bounce landing stories that point at a red batch which does not list them."""
    stories = db.exec(
        select(Story).where(
            Story.project_id == project.id,
            Story.status == StoryStatus.LANDING,
            Story.train_batch_id.is_not(None),  # type: ignore[union-attr]
        )
    ).all()
    for story in stories:
        batch = db.get(TrainBatch, story.train_batch_id)
        if (
            batch is None
            or batch.state != TrainBatchState.RED
            or story.id in json.loads(batch.story_ids or "[]")
        ):
            continue
        reason = f"batch {batch.id} went red without holding this story"
        if not batch.error:
            batch.error = reason
            db.add(batch)
        _bounce(
            db,
            story,
            f"land failed: {reason}",
            {
                "delivery": "push",
                "merge_train": True,
                "train_batch_id": batch.id,
                "feedback": False,
                "reason": reason,
            },
        )
        log.warning("train batch %s: %s", batch.id, reason)
    db.commit()


# ---- flush -----------------------------------------------------------------


def _flush(db: Session, project: Project, batch: TrainBatch, red_runs: int = 0) -> None:
    """Build the batch branch, push it, open the ONE pull request."""
    from .runner import record_event, start_conflict_round

    project_root = project.root
    base = _lane(project, batch)
    members = json.loads(batch.story_ids or "[]")
    if not members:
        batch.state = TrainBatchState.RED
        batch.error = "batch had no members at flush"
        batch.red_runs = red_runs
        db.add(batch)
        db.commit()
        return

    wt = _batch_worktree(project_root, batch.id)
    branch = _batch_branch(batch.id)
    repo = workspaces._repo_root(project_root)
    try:
        _fetch_origin(project_root)
    except workspaces.WorkspaceError as e:
        log.warning("batch %s: fetch before the flush failed: %s", batch.id, e)
        for sid in members:
            story = db.get(Story, sid)
            if story is not None and story.status == StoryStatus.LANDING:
                finish.note_commit_check(db, story, None, ["the remote cannot be read"])
        return  # nothing changed: the next tick retries
    # check every member before anything changes: an unknown verdict makes the
    # whole flush wait, and so does a git failure while resolving a ref. A
    # missing branch cannot be merged, so it goes on below.
    # each member ref is resolved once: only the sha checked is merged
    checks: dict[str, tuple[bool | None, list[str]]] = {}
    pins: dict[str, str] = {}
    waiting = False
    for sid in members:
        story = db.get(Story, sid)
        if story is None or story.status != StoryStatus.LANDING:
            continue
        ref = workspaces.tracking(f"fubala/{sid}")
        try:
            pin = workspaces.find_sha(project_root, ref)
        except workspaces.WorkspaceError as e:
            cause = f"git cannot resolve the story branch: {e}"
            finish.note_commit_check(db, story, None, [cause])
            log.warning("batch %s: cannot check the commits of story %s", batch.id, sid)
            waiting = True
            continue
        pins[sid] = pin  # "": the branch is missing, which fails the merge below
        checks[sid] = finish.check_commits(db, story, pin or ref)
        if checks[sid][0] is None and not pin:
            continue
        finish.note_commit_check(db, story, *checks[sid])
        if checks[sid][0] is None:
            log.warning("batch %s: cannot check the commits of story %s", batch.id, sid)
            waiting = True
    if waiting:
        return  # the next tick retries
    base_ref = workspaces.tracking(base)
    # pin the flush-time base from the SAME base_ref every flush: the done
    # gate later tells "the member's own commit is in main" from "the branch
    # added nothing" by comparing pushed_sha against THIS sha, so a re-flush
    # (crash recovery, update-branch conflict) must re-stamp it consistently
    # even though the re-flush rewrites head_sha.
    try:
        base_sha = workspaces.find_sha(project_root, base_ref)
    except workspaces.WorkspaceError as e:
        log.warning("batch %s: cannot resolve the base: %s", batch.id, e)
        return  # nothing changed: the next tick retries
    # "" means the base is absent: the worktree add below fails the batch
    conflicted: list[str] = []
    landed: list[str] = []
    head_sha = ""
    try:
        _remove_worktree(project_root, wt)  # a crashed earlier attempt
        start = base_sha or base_ref
        _git(repo, "worktree", "add", "--detach", str(wt), start)
        _git(wt, "checkout", "-q", "-B", branch, start)
        for sid in members:
            story = db.get(Story, sid)
            if story is None or story.status != StoryStatus.LANDING:
                # rejected/discarded while the batch was forming: not ours
                _record_note(
                    db,
                    sid,
                    {
                        "delivery": "push",
                        "merge_train": True,
                        "dropped": True,
                        "train_batch_id": batch.id,
                        "feedback": False,
                        "reason": "story left landing before the flush",
                    },
                )
                continue
            ok, bad = checks[sid]
            if ok is False:
                error = finish.unapproved_error(story, bad)
                _bounce(
                    db,
                    story,
                    error,
                    {
                        "delivery": "push",
                        "merge_train": True,
                        "train_batch_id": batch.id,
                        "feedback": False,
                        "reason": error,
                    },
                )
                continue
            try:
                if not pins[sid]:
                    # never by name: the ref could appear after the check
                    raise workspaces.WorkspaceError("the story branch is missing")
                _git(wt, "merge", "--no-ff", pins[sid], "-m", f"train {batch.id}: story {sid}")
                landed.append(sid)
            except workspaces.WorkspaceError:
                files = _conflict_files(wt)
                _abort_merge(wt)
                conflicted.append(sid)
                # an automatic conflict round keeps the story in landing
                # (out of this batch); no round left parks it as before
                if story is not None and not start_conflict_round(
                    db, story, files, list(landed)
                ):
                    detail = (
                        f"land conflict (batch {batch.id}): "
                        + (", ".join(files) if files else "unknown files")
                    )
                    _bounce(
                        db,
                        story,
                        f"land failed: {detail}",
                        {
                            "delivery": "push",
                            "merge_train": True,
                            "train_batch_id": batch.id,
                            "conflict": detail,
                            "files": files,
                            "reason": detail,
                        },
                    )
        if not landed:
            # every member conflicted: nothing to ship, no PR to open
            batch.state = TrainBatchState.RED
            batch.error = "no member merged (conflict round or bounce)"
            batch.red_runs = red_runs
            batch.story_ids = json.dumps(landed)
            db.add(batch)
            db.commit()
            _remove_worktree(project_root, wt)
            return
        head_sha = _git(wt, "rev-parse", "HEAD").strip()
        # Always force: a re-flush (crash recovery, update_branch conflict)
        # rewrites the batch branch and must overwrite its own earlier push.
        _git(wt, "push", "--force", "origin", f"HEAD:refs/heads/{branch}")
    except workspaces.WorkspaceError as e:
        _remove_worktree(project_root, wt)
        _fail_batch(db, project, batch, f"batch could not be built: {e}", red_runs)
        return

    token = forge_errors.read_token(project.pr_token_file or "")
    pr_url: str | None = None
    pr_index: int | None = None
    try:
        html_url, pr_index = forge_for(project).create_pull(
            base_url=project.pr_api_base,
            repo=project.pr_repo,
            token=token,
            head=branch,
            base_branch=base,
            title=f"merge train {batch.id[:8]} ({len(landed)} stories)",
            body="Fubala merge train batch: " + ", ".join(landed),
        )
        pr_url = forge_for(project).public_pr_url(
            html_url,
            api_base=project.pr_api_base,
            web_base=project.pr_web_base,
            repo=project.pr_repo,
            index=pr_index,
        )
    except forge_errors.PullRequestConflictError:
        # crash between the push and the PR create: adopt the one that exists
        try:
            found = forge_for(project).find_open_pull(
                base_url=project.pr_api_base,
                repo=project.pr_repo,
                token=token,
                head=branch,
            )
        except forge_errors.PullRequestError:
            found = None
        if found is None:
            _remove_worktree(project_root, wt)
            _fail_batch(
                db, project, batch, "existing batch PR not adoptable", red_runs
            )
            return
        found_url, pr_index = found
        pr_url = forge_for(project).public_pr_url(
            found_url,
            api_base=project.pr_api_base,
            web_base=project.pr_web_base,
            repo=project.pr_repo,
            index=pr_index,
        )
    except forge_errors.PullRequestError as e:
        _remove_worktree(project_root, wt)
        _fail_batch(db, project, batch, f"PR create failed: {e}", red_runs)
        return
    finally:
        try:
            _remove_worktree(project_root, wt)
        except Exception:  # noqa: BLE001 — cleanup must never fail the flush
            log.exception("batch worktree cleanup failed for %s", batch.id)

    # safety net: a writer outside the lock may have added members after the
    # snapshot; their commit is not in this branch, so they move to the next batch
    db.refresh(batch)
    extras = [
        sid for sid in json.loads(batch.story_ids or "[]") if sid not in members
    ]
    if extras:
        nxt = db.exec(
            select(TrainBatch).where(
                TrainBatch.project_id == project.id,
                TrainBatch.state == TrainBatchState.FORMING,
                TrainBatch.not_before == None,  # noqa: E711 — replacements are sealed
                TrainBatch.target_branch.is_(None)
                if batch.target_branch is None
                else TrainBatch.target_branch == batch.target_branch,
                TrainBatch.id != batch.id,
            )
        ).first()
        if nxt is None:
            nxt = TrainBatch(
                project_id=project.id,
                state=TrainBatchState.FORMING,
                target_branch=batch.target_branch,
            )
            db.add(nxt)
            db.flush()
        nxt.story_ids = json.dumps(json.loads(nxt.story_ids or "[]") + extras)
        db.add(nxt)
        for sid in extras:
            late = db.get(Story, sid)
            if late is not None:
                late.train_batch_id = nxt.id
                db.add(late)
            _record_note(
                db,
                sid,
                {
                    "merge_train": True,
                    "train_batch_id": nxt.id,
                    "moved_from": batch.id,
                    "feedback": False,
                    "reason": f"joined batch {batch.id} after its branch was built; "
                    f"moved to batch {nxt.id}",
                },
            )

    batch.state = TrainBatchState.OPEN
    batch.story_ids = json.dumps(landed)
    batch.pr_url = pr_url
    batch.pr_index = pr_index
    batch.head_sha = head_sha or None
    batch.base_sha = base_sha or None
    batch.red_runs = red_runs
    batch.ci_status = "pending"
    batch.created_at = train_now()
    db.add(batch)
    for sid in landed:
        story = db.get(Story, sid)
        if story is None:
            continue
        story.train_batch_id = batch.id
        story.pr_url = pr_url
        story.pr_index = pr_index
        story.land_state = None
        db.add(story)
        _record_note(
            db,
            sid,
            {
                "delivery": "push",
                "merge_train": True,
                "train_batch_id": batch.id,
                "pr_url": pr_url,
                "pr_index": pr_index,
                "feedback": False,
                "reason": f"merge train batch {batch.id} opened {pr_url}",
            },
        )
        record_event(db, sid, "note", {"train_batch_opened": batch.id})
        # The member worktree is KEPT (spec step 2): a bounced member must
        # keep its own code for the coder's rework. It is discarded only
        # when that member reaches DONE, exactly like the normal land path.
    db.commit()
    for sid in landed:
        story = db.get(Story, sid)
        if story is not None:
            _publish_story(db, story)


def _drop_departed(db: Session, batch: TrainBatch) -> None:
    """Members rejected while the batch was forming leave the train."""
    members = json.loads(batch.story_ids or "[]")
    if not members:
        return
    keep: list[str] = []
    for sid in members:
        story = db.get(Story, sid)
        if story is not None and story.status == StoryStatus.LANDING:
            keep.append(sid)
        elif story is not None:
            story.train_batch_id = None
            db.add(story)
    if keep != members:
        batch.story_ids = json.dumps(keep)
        db.add(batch)
        db.commit()


# ---- judge (the poller side) ----------------------------------------------


def _refresh_head(project: Project, batch: TrainBatch) -> str | None:
    """Re-read the batch branch head from the remote and STORE it.

    CI verdicts are only ever read from this stored head: a status left on a
    sha the branch update replaced is neither red nor green. This is also
    what protects the children of a bisected batch — their heads differ from
    the parent's, so the parent's stale statuses cannot reach them.
    """
    if not project.pr_api_base or not project.pr_repo:
        return batch.head_sha
    try:
        token = forge_errors.read_token(project.pr_token_file or "")
        head = forge_for(project).branch_head(
            project.pr_api_base,
            project.pr_repo,
            token,
            _batch_branch(batch.id),
        )
    except forge_errors.PullRequestError as e:
        log.warning("batch %s head refresh failed: %s", batch.id, e)
        return batch.head_sha
    if head:
        batch.head_sha = head
    return batch.head_sha


# the bounce reason when a member's own commit is missing from the merged
# batch — distinct from "the branch never reached main" so the incident
# shape (branch == base, nothing added) is visible on the board
_LAND_ABSENT = "land failed: story commit absent from merged batch"
_LAND_NOT_IN_MAIN = "land failed: story branch not in main after the batch merge"


def _land_batch(
    db: Session,
    project: Project,
    batch: TrainBatch,
    merge_sha: str | None = None,
    head_sha: str | None = None,
) -> None:
    """The batch PR merged: fetch main, land every member that is in it.

    "Merged" and "our fetch of main contains it" are two observations that
    can legitimately disagree for a moment (the merge commit propagating to
    the refs we can see), so a member that is not an ancestor of main is
    never bounced on a single reading: it dwells first
    (LAND_MISSING_MIN_DWELL, the same shape the land poller uses for merge
    conflicts), and only a missing that persists past the dwell bounces it.
    The dwell stamp lives on story.land_state, so it survives a restart.
    """
    from .runner import record_event

    project_root = project.root
    try:
        _fetch_origin(project_root)
    except workspaces.WorkspaceError as e:
        log.warning("batch %s: fetch for the landing judgement failed: %s", batch.id, e)
        return
    batch.state = TrainBatchState.MERGED
    batch.red_runs = 0
    db.add(batch)
    db.commit()
    for sid in json.loads(batch.story_ids or "[]"):
        story = db.get(Story, sid)
        if story is None or story.train_batch_id != batch.id:
            continue
        if story.status not in (StoryStatus.LANDING, StoryStatus.HUMAN_REVIEW):
            continue
        # done gate: the member's OWN approved commit must be in what the
        # batch landed; a commit subject is never proof
        proof = finish.prove_member(db, story, batch.base_sha, merge_sha, head_sha)
        if proof.ok is None:
            finish.note_unknown(db, story, proof)
            continue
        if not proof.ok:
            seen = _missing_since(story.land_state)
            if seen is None:
                # first reading: start the dwell clock, judge again later
                story.land_state = f"{_LAND_MISSING}:{as_utc_iso(utcnow())}"
                db.add(story)
                db.commit()
                continue
            if (utcnow() - seen).total_seconds() < LAND_MISSING_MIN_DWELL:
                # the merge verdict and our fetch of main can race: keep
                # waiting, never bounce on a fresh reading
                db.add(story)
                db.commit()
                continue
            bounce_message = {
                "in_base": _LAND_ABSENT,
                "absent": _LAND_NOT_IN_MAIN,
            }.get(proof.why) or proof.error
            finish.set_final(db, story, StoryStatus.DONE, proof=proof)  # merged=False
            _bounce(
                db,
                story,
                bounce_message,
                {
                    "delivery": "push",
                    "merge_train": True,
                    "train_batch_id": batch.id,
                    "pr_url": batch.pr_url,
                    "feedback": False,
                    "reason": {
                        "in_base": "story commit absent from the merged batch "
                        "(pushed_sha is the batch base)",
                        "absent": "branch not an ancestor of main after the batch merge",
                    }.get(proof.why, bounce_message),
                },
            )
            continue
        prev = story.status
        finish.set_final(db, story, StoryStatus.DONE, proof=proof)
        story.error = None
        story.land_state = None
        story.train_batch_id = None
        _record_note(
            db,
            sid,
            {
                "delivery": "push",
                "merge_train": True,
                "train_batch_id": batch.id,
                "pr_url": batch.pr_url,
                "merged": True,
                "feedback": False,
                "reason": f"merge train batch {batch.id} merged: {batch.pr_url}",
            },
        )
        record_event(
            db,
            sid,
            "status",
            {
                "from": prev,
                "to": StoryStatus.DONE,
                "landing": True,
                "merge_train": True,
                "merged": True,
                "pr_index": batch.pr_index,
                "pr_url": batch.pr_url,
            },
        )
        resumed = unblock.resume_blocked_dependents(db, story)
        promoted = promote.on_story_done(db, story)
        _publish_story(db, story)
        promote.delete_branch(db, promoted)
        if not batch.target_branch:
            review_trigger.mark_dirty(story.project_id)
        unblock.publish(resumed)
        # the branch is in main now — the worktree has no purpose left.
        # Discarded ONLY here: while the batch is open/red the member keeps
        # its worktree, so a bisect bounce leaves the coder something to
        # rework (workspaces.create rebuilds from main, not the story's own
        # branch, so a discarded worktree would be an empty one).
        try:
            workspaces.discard(project_root, sid)
        except workspaces.WorkspaceError:
            log.debug("discarding landed train member %s failed", sid)


def _split(
    db: Session,
    project: Project,
    batch: TrainBatch,
    failure: str,
    failed_tests: list[str] | None = None,
    logs: str | None = None,
) -> None:
    """Red (twice, or tests failed in CI): bisect the members into two child batches (flushed by the
    tick, one at a time: each target branch runs a single train CI).

    Every split strictly halves, so the recursion terminates at a 1-member
    batch — which bounces its story to the coder instead of splitting."""
    members = json.loads(batch.story_ids or "[]")
    batch.state = TrainBatchState.RED
    batch.red_runs = batch.red_runs + 1
    if failed_tests is not None:
        batch.failed_tests = json.dumps(failed_tests)
    db.add(batch)
    from .runner import record_event

    for sid in members:
        # wakes wait_for_events callers watching for a red train batch
        record_event(db, sid, "train_red", {"batch_id": batch.id, "reason": failure[:200]})
    if len(members) < 2:
        # a 1-member batch is never split: the story goes back to its coder
        story = db.get(Story, members[0]) if members else None
        if story is not None:
            if failed_tests is not None:
                shown = ", ".join(failed_tests[:10]) or (
                    "test ids not in the log tail"
                )
                message = f"land failed: tests failed in CI: {shown}"
                note = {
                    "delivery": "push",
                    "merge_train": True,
                    "train_batch_id": batch.id,
                    "pr_url": batch.pr_url,
                    "ci_failure": failure,
                    "failed_tests": failed_tests,
                    "log_tail": redact_output(logs or "")[-INFRA_LOG_TAIL_CHARS:],
                    "reason": "tests failed in CI",
                }
            else:
                message = f"land failed: {failure}"
                note = {
                    "delivery": "push",
                    "merge_train": True,
                    "train_batch_id": batch.id,
                    "pr_url": batch.pr_url,
                    "ci_failure": failure,
                    "reason": (
                        f"merge train batch {batch.id} failed CI twice: {failure}"
                    ),
                }
            _bounce(db, story, message, note)
        db.commit()
        _retire(
            project,
            batch,
            "red twice, bounced" if failed_tests is None else "tests failed, bounced",
        )
        return
    half = (len(members) + 1) // 2
    halves = [members[:half], members[half:]]
    for child_members in (h for h in halves if h):
        child = TrainBatch(
            project_id=project.id,
            state=TrainBatchState.FORMING,
            story_ids=json.dumps(child_members),
            parent_batch_id=batch.id,
            target_branch=batch.target_branch,
            not_before=train_now(),
            infra_retries=batch.infra_retries,
        )
        db.add(child)
        db.flush()
        for sid in child_members:
            story = db.get(Story, sid)
            if story is not None:
                story.train_batch_id = child.id
                db.add(story)
        db.commit()
        for sid in child_members:
            story = db.get(Story, sid)
            if story is not None:
                what = "red twice" if failed_tests is None else "tests failed"
                note = {
                    "delivery": "push",
                    "merge_train": True,
                    "train_batch_id": child.id,
                    "parent_batch_id": batch.id,
                    "feedback": False,
                    "reason": (
                        f"merge train bisect: batch {batch.id} {what}, "
                        f"retried as {child.id}"
                    ),
                }
                if failed_tests is not None:
                    note["failed_tests"] = failed_tests
                _record_note(db, sid, note)
        db.commit()
    db.commit()
    _retire(
        project,
        batch,
        "red twice, bisected" if failed_tests is None else "tests failed, bisected",
    )


def _re_run(db: Session, project: Project, batch: TrainBatch, failure: str) -> None:
    """First confirmed red: one flake re-run, then judge the NEW head."""
    token = forge_errors.read_token(project.pr_token_file or "")
    # COMMIT the red count BEFORE firing update_branch: a crash in between
    # then resumes with red_runs=1 already stored, so the re-run is never
    # fired twice (idempotent across crashes, per the flake-path contract).
    batch.red_runs = 1
    db.add(batch)
    db.commit()
    try:
        forge_for(project).update_branch(
            base_url=project.pr_api_base,
            repo=project.pr_repo,
            token=token,
            index=int(batch.pr_index),
        )
    except forge_errors.PullRequestError as e:
        log.warning("batch %s re-run failed: %s", batch.id, e)
        # update_branch could not fix the branch (main moved and the merge
        # conflicts): re-flush from current main, keeping the red count
        members = json.loads(batch.story_ids or "[]")
        batch.state = TrainBatchState.RED
        batch.story_ids = json.dumps([])
        db.add(batch)
        db.commit()
        child = TrainBatch(
            project_id=project.id,
            state=TrainBatchState.FORMING,
            story_ids=json.dumps(members),
            parent_batch_id=batch.parent_batch_id,
            target_branch=batch.target_branch,
        )
        db.add(child)
        db.flush()
        for sid in members:
            story = db.get(Story, sid)
            if story is not None:
                story.train_batch_id = child.id
                db.add(story)
        db.commit()
        _flush(db, project, child, red_runs=1)
        _retire(project, batch, "re-flushed from main")
        return
    _refresh_head(project, batch)
    batch.ci_status = "pending"
    batch.created_at = train_now()
    db.add(batch)
    db.commit()
    for sid in json.loads(batch.story_ids or "[]"):
        story = db.get(Story, sid)
        if story is None:
            continue
        _record_note(
            db,
            sid,
            {
                "delivery": "push",
                "merge_train": True,
                "train_batch_id": batch.id,
                "pr_url": batch.pr_url,
                "re_run": True,
                "ci_failure": failure,
                "feedback": False,
                "reason": _RE_RUN_NOTE,
            },
        )
    db.commit()


def _infra_retry(
    db: Session, project: Project, batch: TrainBatch, failure: str, logs: str
) -> None:
    """A CI pod timeout: retry the same members later, no bisect, no red run.

    After INFRA_RETRY_CAP retries the batch goes back to the human gate."""
    members = json.loads(batch.story_ids or "[]")
    no_room = bool(_NO_ROOM_RE.search(_output_lines(f"{failure}\n{logs}")))
    cause = "no room on the dev node" if no_room else "CI pod timeout"
    if batch.infra_retries >= INFRA_RETRY_CAP:
        batch.state = TrainBatchState.RED
        db.add(batch)
        db.commit()
        message = (
            f"land failed: merge train {cause}, "
            f"infra retry cap ({INFRA_RETRY_CAP}) reached"
        )
        for sid in members:
            story = db.get(Story, sid)
            if story is not None and story.train_batch_id == batch.id:
                _bounce(
                    db,
                    story,
                    message,
                    {
                        "delivery": "push",
                        "merge_train": True,
                        "train_batch_id": batch.id,
                        "pr_url": batch.pr_url,
                        "infra_retry_cap": INFRA_RETRY_CAP,
                        "infra_retries": batch.infra_retries,
                        "ci_failure": failure,
                        "log_tail": redact_output(logs)[-INFRA_LOG_TAIL_CHARS:],
                        "feedback": False,
                        "reason": (
                            f"{cause}, infra retry cap ({INFRA_RETRY_CAP}) "
                            "reached"
                        ),
                    },
                )
        log.warning(
            "merge train: batch %s hit the infra retry cap, members bounced",
            batch.id,
        )
        _retire(project, batch, "infra retry cap reached")
        return
    delay = (
        NO_ROOM_RETRY_S
        if no_room
        else min(INFRA_RETRY_BASE_S * (2**batch.infra_retries), INFRA_RETRY_MAX_S)
    )
    not_before = train_now() + timedelta(seconds=delay)
    batch.state = TrainBatchState.RED
    db.add(batch)
    replacement = TrainBatch(
        project_id=project.id,
        state=TrainBatchState.FORMING,
        story_ids=json.dumps(members),
        parent_batch_id=batch.parent_batch_id,
        target_branch=batch.target_branch,
        red_runs=batch.red_runs,
        infra_retries=batch.infra_retries + 1,
        not_before=not_before,
    )
    db.add(replacement)
    db.flush()
    for sid in members:
        story = db.get(Story, sid)
        if story is not None and story.train_batch_id == batch.id:
            story.train_batch_id = replacement.id
            db.add(story)
        _record_note(
            db,
            sid,
            {
                "delivery": "push",
                "merge_train": True,
                "train_batch_id": replacement.id,
                "previous_batch_id": batch.id,
                "infra_retry": replacement.infra_retries,
                "infra_retry_cap": INFRA_RETRY_CAP,
                "next_attempt_at": as_utc_iso(not_before),
                "feedback": False,
                "reason": (
                    f"merge train: {cause} on batch {batch.id}, "
                    f"retrying as {replacement.id} after {delay}s "
                    f"(infra retry {replacement.infra_retries}/{INFRA_RETRY_CAP}), "
                    f"next attempt at {as_utc_iso(not_before)}"
                ),
            },
        )
    db.commit()
    log.warning(
        "merge train: infra timeout on batch %s, retrying as %s in %ss",
        batch.id,
        replacement.id,
        delay,
    )
    _retire(project, batch, "infra timeout")


def _judge(db: Session, project: Project, batch: TrainBatch) -> None:
    """Advance one open batch: merged / red / re-run / wait.

    A MERGED batch is only revisited while a member is still LANDING under
    it (the crash-window resume): once every member is settled the batch is
    inert, and re-reading its PR every tick would be pure Gitea noise.
    """
    if batch.state == TrainBatchState.MERGED:
        pending = False
        for sid in json.loads(batch.story_ids or "[]"):
            story = db.get(Story, sid)
            if (
                story is not None
                and story.train_batch_id == batch.id
                and story.status == StoryStatus.LANDING
            ):
                pending = True
                break
        if not pending:
            return
    if batch.pr_index is None:
        # crash between the push and the PR create: finish the flush
        _flush(db, project, batch, red_runs=batch.red_runs)
        return
    token = forge_errors.read_token(project.pr_token_file or "")
    try:
        info = forge_for(project).get_pull(
            project.pr_api_base, project.pr_repo, token, int(batch.pr_index)
        )
    except forge_errors.PullRequestError as e:
        log.warning("batch %s poll failed: %s", batch.id, e)
        return
    head = _refresh_head(project, batch)
    if info.get("merged"):
        db.add(batch)
        db.commit()
        _land_batch(
            db,
            project,
            batch,
            info.get("merge_commit_sha"),
            info.get("head_sha") or batch.head_sha,
        )
        return
    if info.get("state") == "closed":
        # the batch PR was closed by hand: members go back to the gate
        for sid in json.loads(batch.story_ids or "[]"):
            story = db.get(Story, sid)
            if story is not None and story.train_batch_id == batch.id:
                _bounce(
                    db,
                    story,
                    "land failed: batch pull request closed without merging",
                    {
                        "delivery": "push",
                        "merge_train": True,
                        "train_batch_id": batch.id,
                        "pr_url": batch.pr_url,
                        "feedback": False,
                        "reason": "batch pull request closed without merging",
                    },
                )
        batch.state = TrainBatchState.RED
        db.add(batch)
        db.commit()
        _retire(project, batch, "closed by hand", close=False)
        return
    if not head:
        return
    try:
        status = forge_for(project).combined_status(
            project.pr_api_base, project.pr_repo, token, str(head)
        )
    except forge_errors.PullRequestError as e:
        log.warning("batch %s status read failed: %s", batch.id, e)
        return
    if status:
        # a failed/None read leaves the stored value alone (outage = pending)
        batch.ci_status = str(status)
    if status != "failure":
        # pending / success / unknown: nothing confirmed, nothing to do
        db.add(batch)
        db.commit()
        if status == "success" and batch.target_branch and (
            batch.target_branch != (project.pr_base_branch or "main")
        ):
            # no CI land job exists for a proto target: merge the green PR here
            try:
                _merge_batch(db, project, batch.id, "merge-train", force_reason=None)
            except TrainOpError as e:
                key = (batch.id, str(head))
                if key not in _MERGE_FAIL_LOGGED:
                    _MERGE_FAIL_LOGGED.add(key)
                    log.warning("batch %s green merge failed: %s", batch.id, e)
        return
    try:
        failure = forge_for(project).status_description(
            project.pr_api_base, project.pr_repo, token, str(head)
        )
    except forge_errors.PullRequestError:
        failure = None
    failure = (failure or "").strip() or "CI status failure"
    logs, run_id = forge_for(project).failed_job_logs_with_run(
        project.pr_api_base, project.pr_repo, token, str(head)
    )
    if logs is None:
        log.error(
            "merge train: cannot classify CI failure, job logs API unavailable"
        )
    else:
        kind = _classify_ci_failure(failure, logs)
        if kind == "pytest":
            # a real red run: pytest already reran with --reruns 2
            ids = [redact_secrets(i) for i in _pytest_failures(logs) or []]
            _split(db, project, batch, failure, failed_tests=ids, logs=logs)
            return
        if kind == "infra":
            _infra_retry(db, project, batch, failure, logs)
            return
        if kind == "code":
            lines = _code_failure_lines(logs)
            run_url = (
                f"{project.pr_api_base.rstrip('/')}/{project.pr_repo}/actions/runs/{run_id}"
                if run_id is not None
                else "CI"
            )
            code_failure = f"CI code failure in {run_url}: " + redact_output(" | ".join(lines))
            members = json.loads(batch.story_ids or "[]")
            owner = (
                _code_failure_member(db, project, members, lines)
                if len(members) > 1
                else None
            )
            if owner is not None:
                _bounce_code_member(
                    db, project, batch, owner, f"land failed: {code_failure}"
                )
            else:
                _split(db, project, batch, code_failure, logs=logs)
            return
    if batch.red_runs == 0:
        _re_run(db, project, batch, failure)
    else:
        # second red on the stored head: bisect (or bounce a 1-member batch)
        _split(db, project, batch, failure)


def retire_target_batches(db: Session, project: Project, target: str) -> list[str]:
    """Retire the FORMING and OPEN batches of a prototype branch that is being
    abandoned: batch RED, landing members SUPERSEDED, PR closed. Returns the
    retired batch ids. MERGED batches are left alone."""
    batches = db.exec(
        select(TrainBatch).where(
            TrainBatch.project_id == project.id,
            TrainBatch.target_branch == target,
            TrainBatch.state.in_((TrainBatchState.FORMING, TrainBatchState.OPEN)),
        )
    ).all()
    for batch in batches:
        batch.state = TrainBatchState.RED
        db.add(batch)
    db.commit()
    for batch in batches:
        for sid in json.loads(batch.story_ids or "[]"):
            member = db.get(Story, sid)
            if (
                member is not None
                and member.train_batch_id == batch.id
                and member.status == StoryStatus.LANDING
            ):
                finish.set_final(db, member, StoryStatus.SUPERSEDED)
                member.land_state = None
                db.add(member)
                db.add(StoryNote(story_id=sid, body="prototype abandoned", author="system"))
        db.commit()
        _retire(project, batch, "prototype abandoned", close=True)
    return [b.id for b in batches]


def _unlanded(story: Story) -> None:
    story.merged = False
    finish.clear_approval(story)


def unland(db: Session, project: Project, story: Story, by: str | None) -> None:
    """Operator exit: pull a landing train story back to the human gate."""
    batch = db.get(TrainBatch, story.train_batch_id) if story.train_batch_id else None
    if batch is None or batch.state == TrainBatchState.MERGED:
        raise ValueError("batch is missing or already merged")
    if batch.state == TrainBatchState.FORMING:
        members = [s for s in json.loads(batch.story_ids or "[]") if s != story.id]
        batch.story_ids = json.dumps(members)
        db.add(batch)
        _unlanded(story)
        _bounce(
            db,
            story,
            "land cancelled by operator",
            {
                "delivery": "push",
                "merge_train": True,
                "train_batch_id": batch.id,
                "unland": True,
                "by": by,
                "feedback": False,
                "reason": "land cancelled by operator",
            },
        )
        db.commit()
        return
    batch.state = TrainBatchState.RED
    db.add(batch)
    db.commit()
    for sid in json.loads(batch.story_ids or "[]"):
        member = db.get(Story, sid)
        if member is not None and member.train_batch_id == batch.id:
            _unlanded(member)
            _bounce(
                db,
                member,
                "land cancelled by operator",
                {
                    "delivery": "push",
                    "merge_train": True,
                    "train_batch_id": batch.id,
                    "pr_url": batch.pr_url,
                    "unland": True,
                    "by": by,
                    "feedback": False,
                    "reason": "land cancelled by operator",
                },
            )
    db.commit()
    _retire(project, batch, "unland", close=True)


# ---- the tick (called from the scheduler) ---------------------------------


# A story in any of these statuses is still working its way towards the code
# gate — it will join this very batch as soon as it is approved, so the train
# holds the departure for it (bounded by TRAIN_MAX_HOLD_S, see below).
_PIPELINE_BUSY = (
    StoryStatus.QUEUED,
    StoryStatus.IN_PROGRESS,
    StoryStatus.EXECUTING,
    StoryStatus.AI_REVIEW,
)

# A pipeline that never drains (rate-limited provider, a story parked at a
# gate) must not stall the train forever: past this many seconds AFTER its
# window expired, a batch departs with whatever has joined — busy pipeline
# or not. ONE bound, not a cap-plus-floor pair: departure happens at
# window + TRAIN_MAX_HOLD_S, never later.
TRAIN_MAX_HOLD_S = 900


def _pipeline_busy(db: Session, project: Project) -> bool:
    row = db.exec(
        select(Story.id).where(
            Story.project_id == project.id,
            Story.status.in_(_PIPELINE_BUSY),
        )
    ).first()
    return row is not None


def _last_activity(db: Session, project: Project, batch: TrainBatch) -> datetime | None:
    """The newest timestamp anything happened on this project (a story joined,
    moved status, was created). The train departs only after a full window of
    this being quiet, so a story created a moment after the last member joined
    still makes the same train."""
    from sqlalchemy import func

    last = db.exec(
        select(func.max(Story.updated_at)).where(Story.project_id == project.id)
    ).first()
    stamps = [_as_utc(value) for value in (last, batch.created_at) if value]
    return max(stamps) if stamps else None


def _tick_project(db: Session, project: Project) -> None:
    db.refresh(project)  # an operator pause/resume may have committed since
    _heal_orphans(db, project)

    def _batches(project_id: str = project.id) -> list[TrainBatch]:
        return list(
            db.exec(
                select(TrainBatch)
                .where(TrainBatch.project_id == project_id)
                .order_by(TrainBatch.created_at)
            ).all()
        )

    # judge first: an OPEN batch that went red or merged frees its
    # lane's CI slot for the forming batches below
    for batch in _batches():
        if batch.state in (TrainBatchState.OPEN, TrainBatchState.MERGED):
            # OPEN: judge the batch PR. MERGED: a crash between the
            # commit that stamps the batch merged and the member loop
            # leaves members in LANDING with train_batch_id set — the
            # poller skips them (they are judged by their batch) and
            # the member loop in _land_batch is idempotent, so simply
            # run it again until the last member is settled.
            _judge(db, project, batch)
    batches = _batches()
    # one train CI per target branch at a time, tracked locally in the tick
    busy = {_lane(project, b) for b in batches if b.state == TrainBatchState.OPEN}
    for batch in batches:
        if batch.state != TrainBatchState.FORMING:
            continue
        _drop_departed(db, batch)
        members = json.loads(batch.story_ids or "[]")
        if not members:
            batch.state = TrainBatchState.RED
            batch.error = "all members left landing before departure"
            db.add(batch)
            db.commit()
            continue
        if _lane(project, batch) in busy:
            continue
        if project.train_paused:
            # operator pause: joining and judging go on (a PR merged by hand
            # still lands), only the departure of a forming batch waits
            continue
        if batch.not_before is not None:
            # a replacement batch (bisect child, infra retry) waits
            # only for its backoff and the free slot
            if train_now() < _as_utc(batch.not_before):
                continue
            _flush(db, project, batch, red_runs=batch.red_runs)
            if batch.state == TrainBatchState.OPEN:
                busy.add(_lane(project, batch))
            continue
        started = _as_utc(batch.created_at)
        last = _last_activity(db, project, batch)
        elapsed = (train_now() - started).total_seconds() if started else 0.0
        quiet = (train_now() - last).total_seconds() if last is not None else 0.0
        # hold the departure while a story is still on its way to
        # the code gate (it would join THIS batch) or the project
        # was active inside the window. The hold is BOUNDED: past
        # window + TRAIN_MAX_HOLD_S the batch departs no matter
        # how busy the pipeline is, so a stuck pipeline can never
        # stall the train forever.
        stalled = elapsed >= train_window_s(project) + TRAIN_MAX_HOLD_S
        # test seam: while the flag is set a forming batch NEVER
        # departs — not on the window and not on train_max — so
        # membership at the departure is exactly what the test
        # observed before releasing the flag, never what a timer
        # or a size threshold happened to allow on a loaded node.
        # The stalled bound above still wins, so the flag cannot
        # stall a train forever.
        if TRAIN_HOLD_FORMING and not stalled:
            continue
        if len(members) >= train_max(project) or (
            elapsed >= train_window_s(project)
            and (
                stalled
                or (
                    quiet >= train_window_s(project)
                    and not _pipeline_busy(db, project)
                )
            )
        ):
            _flush(db, project, batch)
            if batch.state == TrainBatchState.OPEN:
                busy.add(_lane(project, batch))


def train_tick(db: Session) -> None:
    """One scheduler pass: form windows, flush due batches, judge open ones."""
    projects = {
        p.id: p
        for p in db.exec(
            select(Project).where(Project.merge_train == True)  # noqa: E712
        ).all()
    }
    for project in projects.values():
        if not train_ready(project):
            continue
        try:
            with _TRAIN_LOCK:
                _tick_project(db, project)
        except Exception:  # noqa: BLE001 — one project never sinks the tick
            log.exception("merge train tick failed for project %s", project.id)


def _member_conflict_rounds(
    db: Session, story_ids: list[str]
) -> dict[str, list[dict[str, Any]]]:
    """Per member, the automatic land-conflict rounds from the story's note
    events (one query for the whole batch). Counted over the whole story, not
    per batch. A finished round carries `outcome`/`park_reason`; older notes
    are classified from their text. A round in progress comes from the newest
    `conflict_round_pending` note while `land_state` says so."""
    from .runner import CONFLICT_ROUND_PREFIX, MAX_CONFLICT_ROUNDS

    out: dict[str, list[dict[str, Any]]] = {sid: [] for sid in story_ids}
    if not story_ids:
        return out
    pending: dict[str, dict[str, Any]] = {}
    events = db.exec(
        select(StoryEvent)
        .where(StoryEvent.story_id.in_(story_ids), StoryEvent.kind == "note")
        .order_by(StoryEvent.id)
    ).all()
    for ev in events:
        try:
            data = json.loads(ev.data or "{}")
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        if data.get("conflict_round") is True:
            reason = str(data.get("reason") or "")
            outcome = data.get("outcome")
            park_reason = data.get("park_reason")
            if outcome not in ("re-landing", "parked"):
                outcome = "re-landing" if reason.endswith("-> re-landing") else "parked"
                park_reason = reason.rsplit("-> ", 1)[-1] if outcome == "parked" else None
            out[ev.story_id].append(
                {
                    "round": data.get("round"),
                    "max_rounds": MAX_CONFLICT_ROUNDS,
                    "files": list(data.get("files") or []),
                    "landed_ids": list(data.get("landed_ids") or []),
                    "mode": data.get("mode"),
                    "outcome": outcome,
                    "park_reason": park_reason,
                }
            )
        elif data.get("conflict_round_pending"):
            pending[ev.story_id] = data
    for sid, data in pending.items():
        story = db.get(Story, sid)
        if story and (story.land_state or "").startswith(CONFLICT_ROUND_PREFIX):
            out[sid].append(
                {
                    "round": data.get("conflict_round_pending"),
                    "max_rounds": MAX_CONFLICT_ROUNDS,
                    "files": list(data.get("files") or []),
                    "landed_ids": list(data.get("landed_ids") or []),
                    "mode": None,
                    "outcome": "running",
                    "park_reason": None,
                }
            )
    return out


def _batch_dict(
    db: Session,
    batch: TrainBatch,
    ci_contexts: dict[str, str] | None = None,
    with_contexts: bool = False,
) -> dict[str, Any]:
    members = []
    story_ids = json.loads(batch.story_ids or "[]")
    rounds = _member_conflict_rounds(db, story_ids)
    for sid in story_ids:
        story = db.get(Story, sid)
        members.append(
            {
                "id": sid,
                "title": (story.title if story else None),
                "status": (story.status if story else None),
                "conflict_rounds": rounds.get(sid, []),
            }
        )
    created = _as_utc(batch.created_at)
    out: dict[str, Any] = {
        "id": batch.id,
        "state": batch.state,
        "pr_url": batch.pr_url,
        "pr_index": batch.pr_index,
        "head_sha": batch.head_sha,
        "red_runs": batch.red_runs,
        "infra_retries": batch.infra_retries,
        "failed_tests": json.loads(batch.failed_tests or "[]"),
        "error": batch.error,
        "ci_status": batch.ci_status,
        "not_before": as_utc_iso(batch.not_before) if batch.not_before else None,
        "next_attempt_at": (
            as_utc_iso(batch.not_before) if batch.not_before else None
        ),
        "parent_batch_id": batch.parent_batch_id,
        "created_at": as_utc_iso(batch.created_at),
        "age_s": (
            max(0, int((train_now() - created).total_seconds())) if created else None
        ),
        "members": members,
    }
    if with_contexts:
        out["ci_contexts"] = ci_contexts
    return out


def _read_contexts(project: Project, batch: TrainBatch) -> dict[str, str] | None:
    """Latest state per CI context on the batch head; None when Gitea cannot
    answer (the view never raises on it)."""
    if not batch.head_sha or not project.pr_api_base or not project.pr_repo:
        return None
    try:
        token = forge_errors.read_token(project.pr_token_file or "")
        statuses = forge_for(project).all_statuses(
            project.pr_api_base, project.pr_repo, token, str(batch.head_sha)
        )
    except forge_errors.PullRequestError:
        return None
    return latest_context_states(statuses)


def train_report(
    db: Session,
    project_id: str,
    limit: int | None = None,
    contexts: bool = False,
) -> list[dict[str, Any]]:
    """GET /projects/{id}/train: the batches with their member stories.

    `contexts` adds `ci_contexts` to every OPEN batch (one Gitea read each),
    so it is opt-in: the board polls this route every few seconds."""
    query = (
        select(TrainBatch)
        .where(TrainBatch.project_id == project_id)
        .order_by(TrainBatch.created_at.desc())
    )
    if limit is not None:
        query = query.limit(limit)
    batches = db.exec(query).all()
    project = db.get(Project, project_id) if contexts else None
    out: list[dict[str, Any]] = []
    for batch in batches:
        wanted = contexts and batch.state == TrainBatchState.OPEN
        found = _read_contexts(project, batch) if wanted and project else None
        out.append(_batch_dict(db, batch, found, wanted))
    return out


# ---- operator operations ---------------------------------------------------
#
# Pause/resume, rerun, bounce, land-now and force-merge. Each holds the train
# lock, takes `by`, and writes a note carrying `by` on every affected member.


class TrainOpError(Exception):
    """An operator refusal; `status` is the HTTP code the route answers."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _operator_batch(db: Session, project: Project, batch_id: str) -> TrainBatch:
    batch = db.get(TrainBatch, batch_id)
    if batch is None or batch.project_id != project.id:
        raise TrainOpError(404, "batch not found")
    return batch


def _wired(project: Project) -> tuple[str, str]:
    if not train_ready(project):
        raise TrainOpError(409, "project has no push delivery / pr_* wiring")
    return project.pr_api_base, project.pr_repo


def _note_members(
    db: Session,
    batch: TrainBatch,
    note: dict[str, Any],
    members: list[str] | None = None,
) -> None:
    for sid in members if members is not None else json.loads(batch.story_ids or "[]"):
        _record_note(db, sid, {"merge_train": True, "train_batch_id": batch.id, **note})
    db.commit()


def _set_pause(
    db: Session, project: Project, paused: bool, by: str, reason: str | None
) -> None:
    with _TRAIN_LOCK:
        db.refresh(project)
        project.train_paused = paused
        project.train_paused_by = by if paused else None
        project.train_pause_reason = reason if paused else None
        project.train_paused_at = utcnow() if paused else None
        project.updated_at = utcnow()
        db.add(project)
        db.commit()
        batches = db.exec(
            select(TrainBatch).where(
                TrainBatch.project_id == project.id,
                TrainBatch.state.in_(
                    (TrainBatchState.FORMING, TrainBatchState.OPEN)
                ),
            )
        ).all()
        for batch in batches:
            landing = []
            for sid in json.loads(batch.story_ids or "[]"):
                story = db.get(Story, sid)
                if story is not None and story.status == StoryStatus.LANDING:
                    landing.append(sid)
            _note_members(
                db,
                batch,
                {
                    "train_paused" if paused else "train_resumed": True,
                    "by": by,
                    "feedback": False,
                    "reason": reason,
                },
                landing,
            )


def pause_train(db: Session, project: Project, by: str, reason: str) -> None:
    _set_pause(db, project, True, by, reason)


def resume_train(db: Session, project: Project, by: str, reason: str | None) -> None:
    _set_pause(db, project, False, by, reason)


def rerun_batch(
    db: Session, project: Project, batch_id: str, by: str
) -> dict[str, Any]:
    """Re-run CI on the batch's current head: same batch, PR and head."""
    with _TRAIN_LOCK:
        base, repo = _wired(project)
        batch = _operator_batch(db, project, batch_id)
        if batch.state != TrainBatchState.OPEN:
            raise TrainOpError(409, f"batch is {batch.state}, only an open batch can rerun")
        try:
            token = forge_errors.read_token(project.pr_token_file or "")
            head = _refresh_head(project, batch)
            run_id = (
                forge_for(project).find_latest_workflow_run(base, repo, token, str(head))
                if head
                else None
            )
            if run_id is None:
                raise TrainOpError(409, f"no workflow run found for head {head}")
            forge_for(project).rerun_workflow_run(base, repo, token, run_id)
        except forge_errors.PullRequestError as e:
            raise TrainOpError(502, f"rerun failed: {e}") from e
        batch.ci_status = "pending"
        db.add(batch)
        db.commit()
        _note_members(
            db,
            batch,
            {
                "rerun": True,
                "by": by,
                "pr_index": batch.pr_index,
                "head_sha": batch.head_sha,
                "run_id": run_id,
            },
        )
        return _batch_dict(db, batch)


def bounce_member(
    db: Session,
    project: Project,
    batch_id: str,
    story_id: str,
    by: str,
    reason: str | None,
) -> dict[str, Any]:
    """Send one member back to the human gate; the rest keep travelling."""
    with _TRAIN_LOCK:
        batch = _operator_batch(db, project, batch_id)
        members = json.loads(batch.story_ids or "[]")
        story = db.get(Story, story_id)
        if story_id not in members or story is None:
            raise TrainOpError(404, "story is not a member of this batch")
        if batch.state not in (TrainBatchState.FORMING, TrainBatchState.OPEN):
            raise TrainOpError(409, f"batch is {batch.state}, nothing to bounce")
        if story.status != StoryStatus.LANDING or story.train_batch_id != batch.id:
            raise TrainOpError(409, f"story is {story.status}, not landing in this batch")
        message = (reason or "").strip() or "bounced by operator"
        note = {
            "delivery": "push",
            "merge_train": True,
            "train_batch_id": batch.id,
            "pr_url": batch.pr_url,
            "bounced": True,
            "by": by,
            "reason": message,
        }
        if batch.state == TrainBatchState.FORMING:
            batch.story_ids = json.dumps([m for m in members if m != story_id])
            db.add(batch)
            _bounce(db, story, f"bounced by operator: {message}", note)
            db.commit()
            return _batch_dict(db, batch)
        _bounce(db, story, f"bounced by operator: {message}", note)
        batch.state = TrainBatchState.RED
        db.add(batch)
        db.commit()
        rest = []
        for sid in members:
            other = db.get(Story, sid)
            if (
                sid != story_id
                and other is not None
                and other.status == StoryStatus.LANDING
                and other.train_batch_id == batch.id
            ):
                rest.append(sid)
        if rest:
            child = TrainBatch(
                project_id=project.id,
                state=TrainBatchState.FORMING,
                story_ids=json.dumps(rest),
                parent_batch_id=batch.id,
                target_branch=batch.target_branch,
                not_before=train_now(),
                infra_retries=batch.infra_retries,
                red_runs=0,
            )
            db.add(child)
            db.flush()
            for sid in rest:
                other = db.get(Story, sid)
                other.train_batch_id = child.id
                db.add(other)
            db.commit()
            _note_members(
                db,
                child,
                {
                    "parent_batch_id": batch.id,
                    "by": by,
                    "feedback": False,
                    "reason": (
                        f"member {story_id} bounced by {by}: batch {batch.id} "
                        f"retried as {child.id}"
                    ),
                },
                rest,
            )
        _retire(project, batch, "member bounced")
        return _batch_dict(db, batch)


def _ci_green(project: Project, batch: TrainBatch) -> str:
    """Raise 409 unless the batch head is green; return the rule applied.

    Required checks (branch protection) when readable: each must be present
    and success. Otherwise EVERY context must be success or skipped and at
    least one must exist; skipped contexts also need a combined status of
    success (a missing read is never green)."""
    base, repo = _wired(project)
    try:
        token = forge_errors.read_token(project.pr_token_file or "")
        head = _refresh_head(project, batch)
        if not head:
            raise TrainOpError(409, "batch has no head sha")
        states = latest_context_states(
            forge_for(project).all_statuses(base, repo, token, str(head))
        )
        required = forge_for(project).required_contexts(
            base, repo, token, batch.target_branch or project.pr_base_branch or "main"
        )
        combined = (
            forge_for(project).combined_status(base, repo, token, str(head))
            if not required and "skipped" in states.values()
            else None
        )
    except forge_errors.PullRequestError as e:
        raise TrainOpError(502, f"cannot read CI status: {e}") from e
    if required:
        rule = "required checks: " + ", ".join(required)
        bad = []
        for pattern in required:
            matched = [c for c in states if fnmatch.fnmatchcase(c, pattern)]
            if not matched:
                bad.append(f"{pattern} (missing)")
            bad.extend(f"{c} ({states[c]})" for c in matched if states[c] != "success")
    else:
        rule = (
            "all contexts green (no readable required checks; "
            "skipped needs combined success)"
        )
        bad = [
            f"{c} ({state})"
            for c, state in states.items()
            if state not in ("success", "skipped")
        ]
        if "skipped" in states.values() and combined != "success":
            bad.append(f"combined status {combined}")
        if not states:
            bad = ["no CI contexts reported"]
    if bad:
        raise TrainOpError(409, f"batch is not green [{rule}]: " + "; ".join(bad))
    return rule


def _merge_batch(
    db: Session,
    project: Project,
    batch_id: str,
    by: str,
    *,
    force_reason: str | None,
    actor: dict[str, str] | None = None,
) -> dict[str, Any]:
    forced = force_reason is not None
    with _TRAIN_LOCK:
        base, repo = _wired(project)
        batch = _operator_batch(db, project, batch_id)
        if batch.state != TrainBatchState.OPEN or batch.pr_index is None:
            raise TrainOpError(
                409,
                "batch has no PR/CI yet"
                if batch.state == TrainBatchState.FORMING
                else f"batch is {batch.state}, only an open batch can merge",
            )
        rule = _ci_green(project, batch)
        db.add(batch)
        db.commit()
        token = forge_errors.read_token(project.pr_token_file or "")
        try:
            if not forced:
                touched = forge_for(project).pull_files(base, repo, token, int(batch.pr_index))
                paths = forge_for(project).ci_paths()
                if touches_ci_paths(touched, paths):
                    raise TrainOpError(
                        409,
                        f"batch touches {', '.join(paths)}: CI changes are not "
                        "landed here, use force-merge with a reason",
                    )
            forge_for(project).merge_pull(
                base,
                repo,
                token,
                int(batch.pr_index),
                str(batch.head_sha),
                force=forced,
            )
        except forge_errors.ProtectedFilesError as e:
            if not forced:
                raise TrainOpError(502, f"merge failed: {e}") from e
            _note_members(
                db,
                batch,
                {
                    "by": by,
                    "feedback": False,
                    "reason": force_reason,
                    "force_merge_refused": True,
                    "error": str(e),
                    "pr_index": batch.pr_index,
                    "head_sha": batch.head_sha,
                },
            )
            raise TrainOpError(
                409,
                "the PR token may not merge protected files: give it that right "
                f"or merge by hand ({e})",
            ) from e
        except forge_errors.PullRequestError as e:
            raise TrainOpError(502, f"merge failed: {e}") from e
        note: dict[str, Any] = {
            "by": by,
            "pr_url": batch.pr_url,
            "pr_index": batch.pr_index,
            "head_sha": batch.head_sha,
            "green_rule": rule,
        }
        if forced:
            note.update({"force_merge": True, "feedback": False, "reason": force_reason})
        else:
            note["land_now"] = True
        if forced and actor is not None:
            # the merge succeeded; committed with the members' notes
            for sid in json.loads(batch.story_ids or "[]"):
                gate_decisions.record(
                    db, sid, "force_merge", "code", by, actor, reason=force_reason
                )
        _note_members(db, batch, note)
        return _batch_dict(db, batch)


def land_batch_now(
    db: Session, project: Project, batch_id: str, by: str
) -> dict[str, Any]:
    """Merge a green OPEN batch PR now; the next tick's _judge lands members."""
    return _merge_batch(db, project, batch_id, by, force_reason=None)


def force_merge_batch(
    db: Session,
    project: Project,
    batch_id: str,
    by: str,
    reason: str,
    actor: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Like land-now but skips the CI-paths refusal. Operator only: no
    code path in the pipeline calls this."""
    return _merge_batch(db, project, batch_id, by, force_reason=reason, actor=actor)
