"""Spec lines that name coordinator work, surfaced at the spec gate so they
get filed with create_task. Kept apart from my_work so the stories router
does not import it."""

from __future__ import annotations

import re

from sqlmodel import Session, select

from .models import Story, StoryEvent, StoryKind, StoryStatus

_STEP = re.compile(r"^\s*(?:\d+[.)]|[-*+])\s")


def coordinator_lines(spec: str | None) -> list[str]:
    """Numbered or bulleted spec lines containing "coordinator", stripped, in order."""
    if not spec:
        return []
    return [
        line.strip()
        for line in spec.splitlines()
        if _STEP.match(line) and "coordinator" in line.lower()
    ]


def _is_spec_gate(db: Session, story: Story) -> bool:
    """Human review with no spec_approved event (my_work's gate rule)."""
    if story.status != StoryStatus.HUMAN_REVIEW:
        return False
    return (
        db.exec(
            select(StoryEvent.id)
            .where(StoryEvent.story_id == story.id, StoryEvent.kind == "spec_approved")
            .limit(1)
        ).first()
        is None
    )


def gate_coordinator_lines(db: Session, story: Story) -> list[str]:
    """Coordinator lines for a code story at the spec gate, else []."""
    if story.kind == StoryKind.CODE and _is_spec_gate(db, story):
        return coordinator_lines(story.spec)
    return []
