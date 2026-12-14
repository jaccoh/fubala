"""Open-task guard for epics: backlog tasks that block closing an epic."""

from __future__ import annotations

from sqlmodel import Session, select

from .models import Story, StoryKind, StoryStatus


def open_tasks(db: Session, epic_id: str) -> list[Story]:
    return list(
        db.exec(
            select(Story)
            .where(
                Story.epic_id == epic_id,
                Story.kind == StoryKind.TASK,
                Story.status == StoryStatus.BACKLOG,
            )
            .order_by(Story.created_at)
        ).all()
    )


def open_tasks_detail(tasks: list[Story]) -> str:
    return "epic has open tasks: " + ", ".join(f"{t.id} ({t.title})" for t in tasks)
