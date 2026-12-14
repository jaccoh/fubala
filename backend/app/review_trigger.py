"""Review trigger: file the urgent review story when the landed-commit count
reaches `review_every`.

`check_project` opens one ReviewCycle and files one prep story in the same
transaction; the open-cycle unique index makes it idempotent, so it is safe
after every done, on poller ticks and at boot. The DONE paths only mark the
project dirty: git runs in the sweep, never in a request or landing path.
"""

from __future__ import annotations

import json
import logging
import re
import threading

from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from . import review_cadence
from .events import bus
from .forge import SubjectMatcher
from .maintenance_epic import get_or_create_maintenance_epic
from .models import (
    Project,
    ReviewCycle,
    Story,
    StoryKind,
    StoryPriority,
    StoryStatus,
    TrainBatch,
    effective_gate,
    utcnow,
)
from .review_guard import cycle_members

log = logging.getLogger(__name__)

REVIEW_CHECK_INTERVAL = 300.0

# a dependent of the review story counts as closed in one of these statuses
CYCLE_CLOSED = (StoryStatus.DONE, StoryStatus.SUPERSEDED)

REVIEW_TEMPLATE = """\
Review the commits in the range below against this checklist. The deliverable \
is small fix stories that depend on this story, plus a final quality-gate \
child that depends on all of them.

- **Slop**: filler comments, needless wrappers, defensive code without a caller.
- **DRY**: logic that was copied instead of shared.
- **Structure**: modules and functions that grew past one job, code in the wrong layer.
- **Type and lint debt**: new ignores, `Any`, noqa and skipped checks.
- **Test quality**: tests that assert nothing, sleep-based waits, missing edge cases.
- **Dead code**: unused functions, flags, settings and files.
- **Docs drift**: README, CLAUDE.md and docstrings that no longer match the code.
- **Scope**: changes that went beyond their story. Each story's spec Goal and \
acceptance are pasted below; "no story" commits are judged against the PR title.

Quality-gate child

File exactly one quality-gate child per cycle, never a second "closed" or \
"fully closed" variant. It is the last entry of the `fubala-children` block, \
its `kind` is `info`, and its `depends_on` names every fix child (by `#N`). \
Its description lists the title of every fix child and says all of the following.

- The spec stage lists each fix child by title, with its id taken from the \
`## Child stories` section of the staged prep spec, and its final status (done, \
or superseded with reason) from the `## Dependencies at pickup` section of \
its prompt.
- The spec stage does NOT run commands, read the board or file stories.
- At the spec gate the coordinator runs the project's checks: verify_command \
`{verify_command}` and test_command `{test_command}`.
- The coordinator attaches the outputs as a note before approving.
- A red check becomes a new story filed by the coordinator.
"""

RANGE_CONTENT_MAX_CHARS = 100000
RANGE_STORY_MAX_CHARS = 1200
RANGE_DIFF_FILE_MAX_CHARS = 3000
RANGE_DIFF_MAX_CHARS = 40000

_dirty: set[str] = set()
_dirty_lock = threading.Lock()


def mark_dirty(project_id: str | None) -> None:
    """Note that a story of this project reached done; the next tick checks it."""
    if not project_id:
        return
    with _dirty_lock:
        _dirty.add(project_id)


def drain_dirty() -> set[str]:
    """Return the dirty project ids and clear the set."""
    with _dirty_lock:
        out = set(_dirty)
        _dirty.clear()
    return out


def has_dirty() -> bool:
    with _dirty_lock:
        return bool(_dirty)


def cycle_holders(db: Session, cycle: ReviewCycle) -> list[dict]:
    """`{id, title, status}` of the review story when it is not done, plus
    every cycle member that is not closed, sorted by id."""
    if not cycle.review_story_id:
        return []
    stories = list(db.exec(select(Story).where(Story.project_id == cycle.project_id)).all())
    members = cycle_members(stories, cycle.review_story_id)
    return [
        {"id": s.id, "title": s.title, "status": s.status}
        for s in sorted(stories, key=lambda s: s.id)
        if s.id in members
        and s.status not in (CYCLE_CLOSED if s.id != cycle.review_story_id else (StoryStatus.DONE,))
    ]


def complete_cycle_if_done(db: Session, cycle: ReviewCycle) -> bool:
    """Mark the cycle done once its review story is done and every other
    cycle member (direct fix children and the quality gate) is closed; True
    when it completed."""
    review = db.get(Story, cycle.review_story_id) if cycle.review_story_id else None
    if review is None or review.status != StoryStatus.DONE:
        return False
    if cycle_holders(db, cycle):
        return False
    cycle.status = "done"
    cycle.completed_at = utcnow()
    db.add(cycle)
    db.commit()
    log.info("review trigger: cycle %s of project %s completed", cycle.id, cycle.project_id)
    return True


def _requeue_postponed(db: Session, project: Project, cycle: ReviewCycle) -> None:
    """A postponed cycle ends its postponement at 2 x `review_every`: the
    review story comes back queued and urgent, and clearing `postponed_at`
    restores the freeze. `postponed_by` stays, so the cycle cannot be
    postponed a second time."""
    from .runner import record_event, story_payload

    counted = review_cadence.count_since(project, db)
    if counted["status"] != "ok" or counted["commits_since"] < 2 * project.review_every:
        return
    cycle.postponed_at = None
    db.add(cycle)
    review = db.get(Story, cycle.review_story_id) if cycle.review_story_id else None
    payload = None
    if review is not None and review.status == StoryStatus.BACKLOG:
        review.status = StoryStatus.QUEUED
        review.priority = StoryPriority.URGENT
        review.queued_at = utcnow()
        review.updated_at = utcnow()
        db.add(review)
        record_event(
            db,
            review.id,
            "status",
            {
                "from": StoryStatus.BACKLOG,
                "to": StoryStatus.QUEUED,
                "review_cycle": cycle.id,
                "postponement_ended": True,
                "commits_since": counted["commits_since"],
            },
        )
        payload = story_payload(review)
    db.commit()
    if payload is not None:
        bus.publish("story", {"story": payload})
    log.info(
        "review trigger: postponement of cycle %s of project %s ended at %s commits",
        cycle.id, project.id, counted["commits_since"],
    )


def _spec_section(spec: str | None, heading: str) -> str:
    """The body of one `## <heading>` section of a spec, or ""."""
    m = re.search(rf"^## {re.escape(heading)}[ \t]*\n(.*?)(?=^## |\Z)", spec or "", re.M | re.S)
    return m[1].strip() if m else ""


def _story_entry(story: Story, number: str) -> str:
    """One merged story: PR number, title, spec Goal and acceptance, capped."""
    acceptance = (story.acceptance or "").strip() or _spec_section(
        story.spec, "Acceptance checks"
    )
    entry = (
        f"- #{number} {story.title} (story {story.id})\n"
        f"Goal:\n{_spec_section(story.spec, 'Goal') or '(none)'}\n"
        f"Acceptance:\n{acceptance or '(none)'}"
    ).replace("```", "'''")  # pasted text never opens a fence
    if len(entry) > RANGE_STORY_MAX_CHARS:
        entry = entry[:RANGE_STORY_MAX_CHARS] + "\n[cut]"
    return entry


def _commit_entries(
    db: Session,
    project: Project,
    sha: str,
    subject: str,
    patterns: tuple[SubjectMatcher, re.Pattern[str]],
) -> list[str]:
    """The entries of one first-parent commit that is not noise."""
    story_re, train_re = patterns
    m = story_re.match(subject)
    if m:
        story_id = review_cadence.merged_story_id(db, project, m)
        story = db.get(Story, story_id) if story_id else None
        if story is not None and story.project_id == project.id:
            return [_story_entry(story, m["pr"])]
    m = train_re.match(subject)
    if m:
        batch = db.get(TrainBatch, m["ref"])
        if batch is not None and batch.project_id == project.id:
            try:
                members = json.loads(batch.story_ids or "[]")
            except ValueError:
                members = []
            stories = [db.get(Story, sid) for sid in members] if isinstance(members, list) else []
            entries = [
                _story_entry(s, m["pr"])
                for s in stories
                if s is not None and s.project_id == project.id
            ]
            if entries:
                return entries
    return [f"- {sha[:8]} {subject}\nno story: judge Scope against the PR title"]


def _diff_blocks(diff: str) -> tuple[list[str], list[str]]:
    """(one closed fence per file, notes naming each file cut or omitted)."""
    blocks: list[str] = []
    notes: list[str] = []
    total = 0
    for chunk in re.split(r"^(?=diff --git )", diff, flags=re.M):
        if not chunk.strip():
            continue
        path = chunk.splitlines()[0].rpartition(" b/")[2]
        chunk = chunk.rstrip("\n").replace("```", "'''")
        cut = len(chunk) > RANGE_DIFF_FILE_MAX_CHARS
        chunk = chunk[:RANGE_DIFF_FILE_MAX_CHARS]
        if total + len(chunk) > RANGE_DIFF_MAX_CHARS:
            notes.append(f"- {path} (omitted)")
            continue
        total += len(chunk)
        if cut:
            chunk += "\n[cut]"
            notes.append(f"- {path} (cut at {RANGE_DIFF_FILE_MAX_CHARS} chars)")
        blocks.append(f"```diff\n{chunk}\n```")
    return blocks, notes


def _range_content(db: Session, project: Project, from_sha: str, to_sha: str) -> str:
    """Everything the spec session needs, as it has no git and no story tool:
    every first-parent commit of the range (the merged story's Goal and
    acceptance, a "no story" marker or an "excluded" marker), `git diff
    --stat` and the range diff per file, capped. Triple backticks in pasted
    text become ''' so every fence stays closed. Never raises: a git failure
    is reported in the returned text."""
    try:
        found = review_cadence.primary_checkout(db, project)
        if found is None:
            return "Range content could not be collected: no primary repo checkout"
        checkout = found[0]
        rng = f"{from_sha}..{to_sha}"
        patterns = review_cadence.merge_patterns(project)
        commits = review_cadence.list_commits(checkout, rng, train_re=patterns[1])
        if commits is None:
            return "Range content could not be collected: git rev-list failed"
        code, stat = review_cadence.run_git(checkout, "diff", "--stat=110", rng)
        if code != 0:
            return f"Range content could not be collected: git diff exited {code}"
        code, diff = review_cadence.run_git(checkout, "diff", rng)
        if code != 0:
            return f"Range content could not be collected: git diff exited {code}"
        entries: list[str] = []
        for sha, subject, noise in commits:
            if noise:
                entries.append(f"- {sha[:8]} {subject}\nexcluded ({noise}): not reviewed")
            else:
                entries += _commit_entries(db, project, sha, subject, patterns)
        block = "Commits in range (first-parent, newest first):\n" + (
            "\n".join(entries) or "No commits in range."
        )
        block += f"\n\n```\n{stat}\n```"
        blocks, notes = _diff_blocks(diff)
        if blocks:
            block += "\n\nRange diff:\n" + "\n".join(blocks)
        if notes:
            block += "\n\nCut or omitted from the range diff:\n" + "\n".join(notes)
        if len(block) > RANGE_CONTENT_MAX_CHARS:
            block = block[:RANGE_CONTENT_MAX_CHARS]
            if block.count("```") % 2:
                # the cut fell inside a fence: close it within the cap
                block = block[: max(RANGE_CONTENT_MAX_CHARS - 4, 0)]
                if block.count("```") % 2:
                    block += "\n```"
            block += f"\n[cut at {RANGE_CONTENT_MAX_CHARS} chars; full range is {rng}]"
        return (
            f"{block}\n\nRead the changed files at HEAD for anything cut. "
            '"no story" commits are judged on the diff alone, with Scope against the PR title.'
        )
    except Exception as e:  # noqa: BLE001 - git never blocks filing
        log.warning("review trigger: range content of project %s failed: %s", project.id, e)
        return f"Range content could not be collected: {type(e).__name__}: {e}"


def check_project(db: Session, project: Project) -> str | None:
    """File the review story when it is due; the new story id, or None."""
    from .runner import record_event, story_payload

    if project.review_every <= 0:
        return None
    project_id = project.id
    open_cycle = db.exec(
        select(ReviewCycle).where(
            ReviewCycle.project_id == project_id, ReviewCycle.status == "open"
        )
    ).first()
    if open_cycle is not None and not complete_cycle_if_done(db, open_cycle):
        if open_cycle.postponed_at is not None:
            _requeue_postponed(db, project, open_cycle)
        return None
    counted = review_cadence.count_since(project, db)
    if counted["status"] != "ok" or counted["commits_since"] < project.review_every:
        return None
    head = review_cadence.resolve_head(db, project)
    if head is None:
        return None
    from_sha = counted["baseline_sha"]
    range_content = _range_content(db, project, from_sha, head)
    template = REVIEW_TEMPLATE.format(
        verify_command=project.verify_command or "(not set)",
        test_command=project.test_command or "(not set)",
    )
    try:
        cycle = ReviewCycle(project_id=project_id, from_sha=from_sha, to_sha=head)
        db.add(cycle)
        epic_id, _ = get_or_create_maintenance_epic(db.connection(), project_id)
        story = Story(
            title=f"Review {from_sha[:8]}..{head[:8]}",
            description=(
                f"{template}\nCommit range: `{from_sha}..{head}`\n\n{range_content}\n"
            ),
            kind=StoryKind.PREP,
            priority=StoryPriority.URGENT,
            status=StoryStatus.QUEUED,
            queued_at=utcnow(),
            tier=1,
            tier_reason="review cycle auto-filed",
            created_by="agent",
            project_id=project_id,
            epic_id=epic_id,
            model=None,
            skill=None,
            gate_spec=effective_gate(None, project.default_gate_spec),
            gate_code=effective_gate(None, project.default_gate_code),
        )
        db.add(story)
        db.flush()
        cycle.review_story_id = story.id
        db.add(cycle)
        record_event(
            db,
            story.id,
            "created",
            {"title": story.title, "status": story.status, "tier": story.tier},
        )
        db.commit()
    except IntegrityError:
        # another checker opened the cycle first (uq_review_cycles_one_open)
        db.rollback()
        return None
    bus.publish("story", {"story": story_payload(story)})
    log.info("review trigger: filed story %s for project %s", story.id, project_id)
    return story.id


def check_all(engine: Engine, only: set[str] | None = None) -> None:
    """Check every project, or just the ids in `only`; one bad project never stops the rest.

    Without `only` the dirty set is drained and every project is checked. With `only` the
    dirty set is left alone (the caller drained it) and unknown ids are skipped.
    """
    if only is None:
        drain_dirty()
        with Session(engine) as db:
            project_ids = list(db.exec(select(Project.id)).all())
    else:
        project_ids = list(only)
    for project_id in project_ids:
        try:
            with Session(engine) as db:
                project = db.get(Project, project_id)
                if project is not None:
                    check_project(db, project)
        except Exception:  # noqa: BLE001 - one project never sinks the sweep
            log.exception("review trigger: check of project %s failed", project_id)
