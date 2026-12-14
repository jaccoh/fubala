"""The per-project maintenance epic: home of every story filed without an epic."""

from __future__ import annotations

import json

from sqlalchemy import and_, insert, select
from sqlalchemy.engine import Connection

from .models import Epic, EpicEvent, EpicProject, new_id, utcnow

TITLE = "maintenance"


def get_or_create_maintenance_epic(conn: Connection, project_id: str) -> tuple[str, str]:
    """Return (epic_id, title) of the project's maintenance epic, creating it on demand."""
    e, ep = Epic.__table__, EpicProject.__table__
    found = conn.execute(
        select(e.c.id, e.c.title)
        .join(ep, ep.c.epic_id == e.c.id)
        .where(and_(ep.c.project_id == project_id, e.c.is_maintenance.is_(True)))
        .order_by(e.c.created_at, e.c.id)
    ).first()
    if found is not None:
        return found[0], found[1]
    now = utcnow()
    epic_id = new_id()
    conn.execute(
        insert(e).values(
            id=epic_id,
            title=TITLE,
            description="",
            status="open",
            goal="",
            in_scope="",
            out_of_scope="",
            done_criterion="",
            state="active",
            is_maintenance=True,
            created_at=now,
            updated_at=now,
        )
    )
    conn.execute(insert(ep).values(epic_id=epic_id, project_id=project_id, rank=None))
    conn.execute(
        insert(EpicEvent.__table__).values(
            epic_id=epic_id,
            kind="created",
            data=json.dumps(
                {
                    "title": TITLE,
                    "is_maintenance": True,
                    "project_id": project_id,
                    "actor_role": "system",
                }
            ),
            created_at=now,
        )
    )
    return epic_id, TITLE
