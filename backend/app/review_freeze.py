"""Soft freeze: while a project has an open, non-postponed ReviewCycle, its
queued normal-priority code stories wait behind the review.

The freeze is read from the DB on every check (restart contract): nothing is
cached. The cycle's review story and its cycle members (the same
`cycle_members` that `complete_cycle_if_done` uses: direct fix children and
the quality gate) are exempt; so is
everything past pickup. Past pickup includes a story with `base_ref` set
that a provider-limit requeue put back to QUEUED.
"""

from __future__ import annotations

import json

from sqlmodel import Session, col, select

from .models import ReviewCycle, Story, StoryKind, StoryPriority, StoryStatus
from .refs import UNBLOCKS_PREFIX
from .review_guard import cycle_members


def frozen_project_cycles(db: Session) -> dict[str, set[str] | None]:
    """project_id -> exempt story ids of every open cycle that is not
    postponed: the review story plus its cycle members, or None
    when the cycle has no review story. A cycle whose review story is failed
    is skipped: it stays open, but it does not freeze the queue."""
    rows = db.exec(
        select(ReviewCycle).where(
            ReviewCycle.status == "open", col(ReviewCycle.postponed_at).is_(None)
        )
    ).all()
    cycles: dict[str, set[str] | None] = {c.project_id: None for c in rows}
    roots = {c.project_id: c.review_story_id for c in rows if c.review_story_id}
    if roots:
        by_project: dict[str, list[Story]] = {pid: [] for pid in roots}
        for s in db.exec(select(Story).where(col(Story.project_id).in_(list(roots)))).all():
            by_project[s.project_id].append(s)
        for pid, root in roots.items():
            if any(s.id == root and s.status == StoryStatus.FAILED for s in by_project[pid]):
                del cycles[pid]
                continue
            cycles[pid] = _widen(by_project[pid], cycle_members(by_project[pid], root))
    return cycles


def _widen(stories: list[Story], tree: set[str]) -> set[str]:
    """The tree plus what its members need: their `depends_on` ids, every
    story with an `unblocks:<member>` ref, and the transitive `depends_on`
    closure of those, so a fix child cannot deadlock behind the freeze."""
    by_id = {s.id: s for s in stories}
    deps = {s.id: json.loads(s.depends_on or "[]") for s in stories}
    added: list[str] = []
    for sid in tree:
        added.extend(d for d in deps.get(sid, []) if d in by_id)
    for s in stories:
        if any(
            r.strip().startswith(UNBLOCKS_PREFIX)
            and r.strip()[len(UNBLOCKS_PREFIX):].strip() in tree
            for r in json.loads(s.refs or "[]")
        ):
            added.append(s.id)
    exempt = set(tree)
    while added:
        sid = added.pop()
        if sid in exempt:
            continue
        exempt.add(sid)
        added.extend(d for d in deps.get(sid, []) if d in by_id)
    return exempt


def is_frozen(
    db: Session, story: Story, cycles: dict[str, set[str] | None] | None = None
) -> bool:
    """True when the soft freeze holds this story back from pickup. `cycles`
    is a `frozen_project_cycles` result, so a tick runs two queries in total
    and none per story. A story with `base_ref` set is past pickup (a
    provider-limit requeue may have put it back to QUEUED) and is never held."""
    if (
        story.base_ref
        or story.status != StoryStatus.QUEUED
        or story.kind != StoryKind.CODE
        or story.priority != StoryPriority.NORMAL
        or story.project_id is None
    ):
        return False
    if cycles is None:
        cycles = frozen_project_cycles(db)
    if story.project_id not in cycles:
        return False
    exempt = cycles[story.project_id]
    if exempt is None:
        return True
    return story.id not in exempt


def freeze_reason(
    db: Session, story: Story, cycles: dict[str, set[str] | None] | None = None
) -> str | None:
    """Why the soft freeze holds this story, naming the cycle and its review
    story; None when it is not frozen."""
    if not is_frozen(db, story, cycles):
        return None
    cycle = db.exec(
        select(ReviewCycle).where(
            ReviewCycle.project_id == story.project_id,
            ReviewCycle.status == "open",
            col(ReviewCycle.postponed_at).is_(None),
        )
    ).first()
    if cycle is None:
        return None
    review = db.get(Story, cycle.review_story_id) if cycle.review_story_id else None
    if review is None:
        return f"waiting behind review cycle {cycle.id} (no review story)"
    return f"waiting behind review cycle {cycle.id}, review story {review.id} ({review.status})"
