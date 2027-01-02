"""Auto-resume of blocked dependents.

`Runner._cascade_failure` parks waiting dependents of a failed story as
`blocked`. A retry restores untouched ones (routers/stories.py); this module
covers every other way the dependency ends up done (approve, land, merge,
reconcile) and the boot sweep for a `done` that happened during a restart.
Every function is idempotent: a story that is not `blocked` is left alone.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from .db import session_scope
from .event_data import read_event_data
from .events import bus
from .models import Story, StoryEvent, StoryStatus, utcnow

log = logging.getLogger(__name__)

RESUMABLE_FROM = (StoryStatus.BACKLOG, StoryStatus.QUEUED)
_STILL_BAD = (
    StoryStatus.FAILED,
    StoryStatus.BLOCKED,
    StoryStatus.SUPERSEDED,
    StoryStatus.WAITING,
)


def depends_on(story: Story) -> list[str]:
    return _parse_depends_on(story.depends_on)


def _parse_depends_on(raw: str | None) -> list[str]:
    try:
        parsed = json.loads(raw or "[]")
    except ValueError:
        return []
    return [d for d in parsed if isinstance(d, str)] if isinstance(parsed, list) else []


def dependent_ids(db: Session, story_ids: set[str]) -> list[str]:
    """Ids (in scan order) of the stories that depend on any of `story_ids`.

    Reads only id and depends_on and parses the JSON in Python: a SQL substring
    match would give false hits on id prefixes.
    """
    rows = db.exec(select(Story.id, Story.depends_on)).all()
    return [sid for sid, raw in rows if story_ids & set(_parse_depends_on(raw))]


def live_dependents(
    db: Session,
    story_ids: set[str],
    *,
    skip_cancelled: bool = False,
    exclude: set[str] = frozenset(),
) -> list[Story]:
    """Stories (sorted by id) that depend on any of `story_ids` and are not done or superseded."""
    ids = [i for i in dependent_ids(db, story_ids) if i not in exclude]
    if not ids:
        return []
    return sorted(
        (
            s
            for s in db.exec(select(Story).where(Story.id.in_(ids))).all()
            if s.status not in (StoryStatus.DONE, StoryStatus.SUPERSEDED)
            and not (
                skip_cancelled
                and s.status == StoryStatus.FAILED
                and (s.error or "").startswith("cancelled by ")
            )
        ),
        key=lambda s: s.id,
    )


def _block_event(db: Session, dependent: Story) -> dict | None:
    events = db.exec(
        select(StoryEvent)
        .where(StoryEvent.story_id == dependent.id, StoryEvent.kind == "status")
        .order_by(StoryEvent.id.desc())
    ).all()
    for event in events:
        data = read_event_data(event.data)
        if data.get("to") == StoryStatus.BLOCKED:
            return data
    return None


def resume_target(db: Session, dependent: Story) -> str | None:
    """The status a blocked dependent goes back to, or None when it stays."""
    if dependent.status != StoryStatus.BLOCKED:
        return None
    block = _block_event(db, dependent)
    # a migrated block has from=failed; its pre-block status is in resume_to
    origin = (block or {}).get("resume_to") or (block or {}).get("from")
    kind = (block or {}).get("block_kind")
    if block is None or kind not in ("failed", "waiting") or origin not in RESUMABLE_FROM:
        return None
    for dep_id in depends_on(dependent):
        dep = db.get(Story, dep_id)
        if dep is not None and dep.status in _STILL_BAD:
            return None
        # a waiting block lifts only when the prerequisite is done
        if kind == "waiting" and (dep is None or dep.status != StoryStatus.DONE):
            return None
    return origin


def _resume(db: Session, dependent: Story, target: str, note: str) -> dict[str, Any]:
    from .runner import story_payload

    dependent.status = target
    dependent.error = None
    dependent.updated_at = utcnow()
    db.add(dependent)
    db.add(
        StoryEvent(
            story_id=dependent.id,
            kind="status",
            data=json.dumps({"from": StoryStatus.BLOCKED, "to": target, "resumed": True}),
        )
    )
    data = {"feedback": False, "reason": note}
    db.add(StoryEvent(story_id=dependent.id, kind="note", data=json.dumps(data)))
    return story_payload(dependent)


def _dependents(db: Session, story_id: str) -> list[Story]:
    blocked = db.exec(select(Story).where(Story.status == StoryStatus.BLOCKED)).all()
    return [s for s in blocked if story_id in depends_on(s)]


def resume_blocked_dependents(
    db: Session, done_story: Story, _seen: set[str] | None = None
) -> list[dict[str, Any]]:
    """Resume the blocked dependents of a story that just became done, depth
    first. Runs in the caller's session; the caller commits, then publishes
    the returned payloads."""
    seen = _seen if _seen is not None else {done_story.id}
    payloads: list[dict[str, Any]] = []
    for dependent in _dependents(db, done_story.id):
        if dependent.id in seen:
            continue
        target = resume_target(db, dependent)
        if target is None:
            continue
        seen.add(dependent.id)
        payloads.append(
            _resume(db, dependent, target, f"resumed: dependency {done_story.title} done")
        )
        payloads.extend(resume_blocked_dependents(db, dependent, seen))
    return payloads


def publish(payloads: list[dict[str, Any]]) -> None:
    for payload in payloads:
        bus.publish("story", {"story": payload})


def sweep_resumable(engine: Engine) -> None:
    """Boot sweep: resume every blocked story whose block no longer holds."""
    payloads: list[dict[str, Any]] = []
    with session_scope(engine) as db:
        # Repeat until stable: a resume can free a dependent visited earlier in
        # the same pass (grandchild before child, diamonds).
        progress = True
        while progress:
            progress = False
            for story in db.exec(select(Story).where(Story.status == StoryStatus.BLOCKED)).all():
                target = resume_target(db, story)
                if target is None:
                    continue
                block = _block_event(db, story) or {}
                dep_id = block.get("blocked_on")
                dep = db.get(Story, dep_id) if dep_id else None
                title = dep.title if dep is not None else dep_id
                now = dep.status if dep is not None else "gone"
                note = f"resumed: dependency {title} no longer failed (now {now})"
                payloads.append(_resume(db, story, target, note))
                progress = True
    publish(payloads)
