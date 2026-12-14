"""Waiting queue: a story parked with a reason and a UTC end date.

`park` / `unpark` run in the caller's session (the caller commits, then
publishes the returned payload and calls `block_dependents`). `release_due` is
the scheduler sweep: it reads the DB on every call, so a restart loses
nothing."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from .db import session_scope
from .events import bus
from .models import Story, StoryEvent, StoryNote, StoryStatus, utcnow
from .schemas import as_utc_iso

log = logging.getLogger(__name__)

WAIT_THEN = (StoryStatus.QUEUED, StoryStatus.BACKLOG)
MAX_REASON = 300


def as_utc(dt: datetime) -> datetime:
    """A naive datetime counts as UTC."""
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _event(db: Session, story_id: str, data: dict[str, Any]) -> None:
    db.add(StoryEvent(story_id=story_id, kind="status", data=json.dumps(data)))


def park(
    db: Session, story: Story, until: datetime, reason: str, then: str, by: str
) -> dict[str, Any]:
    """Put `story` in `waiting`; raises ValueError on bad input. Returns the
    story payload to publish after the commit."""
    from .runner import story_payload

    reason = (reason or "").strip()
    if not reason:
        raise ValueError("wait_reason is required")
    if "\n" in reason or "\r" in reason:
        raise ValueError("wait_reason must be a single line")
    if len(reason) > MAX_REASON:
        raise ValueError(f"wait_reason must be at most {MAX_REASON} characters")
    until = as_utc(until)
    if until <= utcnow():
        raise ValueError("wait_until must be in the future")
    if then not in WAIT_THEN:
        raise ValueError("wait_then must be queued or backlog")
    prev = story.status
    story.status = StoryStatus.WAITING
    story.wait_reason = reason
    story.wait_until = until
    story.wait_then = then
    story.error = None
    story.updated_at = utcnow()
    db.add(story)
    _event(
        db,
        story.id,
        {
            "from": prev,
            "to": StoryStatus.WAITING,
            "parked": True,
            "reason": reason,
            "until": as_utc_iso(until),
            "then": then,
            "by": by,
        },
    )
    # dependents an earlier failure blocked now wait on a waiting story
    for dependent in db.exec(select(Story).where(Story.status == StoryStatus.BLOCKED)).all():
        if story.id in _depends_on(dependent) and (dependent.error or "").startswith(
            "dependency failed: "
        ):
            dependent.error = f"dependency waiting: {story.title}"
            db.add(dependent)
    return story_payload(story)


def _depends_on(story: Story) -> list[str]:
    try:
        parsed = json.loads(story.depends_on or "[]")
    except ValueError:
        return []
    return [d for d in parsed if isinstance(d, str)] if isinstance(parsed, list) else []


def block_dependents(engine: Engine, story_id: str) -> None:
    """Block the backlog/queued dependents of a story that was just parked
    (after the park commit)."""
    from .runner import cascade_failure

    cascade_failure(engine, story_id, kind="waiting")


def _release(db: Session, story: Story, extra: dict[str, Any]) -> dict[str, Any]:
    """Move a waiting story to its `wait_then` (default queued) and return its
    payload. `extra` follows `from`/`to` in the event data."""
    from .runner import story_payload

    target = story.wait_then if story.wait_then in WAIT_THEN else StoryStatus.QUEUED
    story.status = target
    if target == StoryStatus.QUEUED:
        story.queued_at = utcnow()
    story.updated_at = utcnow()
    db.add(story)
    _event(db, story.id, {"from": StoryStatus.WAITING, "to": target, **extra})
    db.flush()  # the listener clears wait_*; snapshot after it
    return story_payload(story)


def unpark(db: Session, story: Story, by: str) -> dict[str, Any]:
    """Move a waiting story to its `wait_then` at once; the fields clear in the
    status-change listener."""
    reason, until = story.wait_reason, story.wait_until  # read before the listener clears them
    return _release(
        db,
        story,
        {
            "unparked": True,
            "reason": reason,
            "until": as_utc_iso(until) if until else None,
            "by": by,
        },
    )


def release_due(engine: Engine, now: datetime) -> None:
    """Scheduler sweep: every waiting story whose end date has passed goes to
    its `wait_then`."""
    now = as_utc(now)
    payloads: list[dict[str, Any]] = []
    with session_scope(engine) as db:
        waiting = db.exec(select(Story).where(Story.status == StoryStatus.WAITING)).all()
        for story in waiting:
            if story.wait_until is None or as_utc(story.wait_until) > now:
                continue
            # the status-change listener clears wait_*: read them first
            reason = story.wait_reason or ""
            until = as_utc_iso(as_utc(story.wait_until))
            db.add(
                StoryNote(story_id=story.id, body=f"back from waiting: {reason}", author="fubala")
            )
            payloads.append(_release(db, story, {"waited": True, "reason": reason, "until": until}))
    for payload in payloads:
        bus.publish("story", {"story": payload})
