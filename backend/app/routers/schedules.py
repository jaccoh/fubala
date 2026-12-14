"""Schedules: cron-driven story templates. Reads are open, writes human-only."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator
from sqlmodel import Session, col, select

from ..auth import require_human
from ..db import session_scope
from ..models import Project, Schedule, ScheduleFiring, Story, StoryGate, StoryKind, utcnow
from ..schedules import next_match
from ..schemas import as_utc_iso

router = APIRouter(prefix="/schedules", tags=["schedules"])

HINT = "ask a human to manage the schedule in Settings"
FIRINGS_SHOWN = 20


class _ScheduleFields(BaseModel):
    # null, or {"kind": "open_pull_requests", "head_prefix": "<1..100 chars>"}
    input_block: object = None

    @field_validator("input_block")
    @classmethod
    def _input_block_shape(cls, value: object) -> object:
        if value is None:
            return None
        prefix = value.get("head_prefix") if isinstance(value, dict) else None
        if (
            not isinstance(value, dict)
            or set(value) != {"kind", "head_prefix"}
            or value["kind"] != "open_pull_requests"
            or not isinstance(prefix, str)
            or not 1 <= len(prefix) <= 100
        ):
            raise ValueError(
                'input_block must be null or {"kind": "open_pull_requests",'
                ' "head_prefix": "<1..100 chars>"}'
            )
        return value

    @field_validator("gate_spec", "gate_code", check_fields=False)
    @classmethod
    def _gate_must_be_known(cls, value: str | None) -> str | None:
        if value is not None and value not in StoryGate.ALL:
            raise ValueError(f"gate must be one of {list(StoryGate.ALL)}")
        return value

    @field_validator("kind", check_fields=False)
    @classmethod
    def _kind_must_be_known(cls, value: str | None) -> str | None:
        allowed = [k for k in StoryKind.ALL if k != StoryKind.TASK]
        if value is not None and value not in allowed:
            raise ValueError(f"kind must be one of {allowed}")
        return value


class ScheduleCreate(_ScheduleFields):
    name: str = Field(min_length=1, max_length=100)
    project_id: str
    cron: str
    timezone: str = "UTC"
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=20_000)
    acceptance: str = Field(default="", max_length=20_000)
    kind: str = StoryKind.CODE
    enabled: bool = True
    gate_spec: str = StoryGate.HUMAN
    gate_code: str = StoryGate.HUMAN


class ScheduleUpdate(_ScheduleFields):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    project_id: str | None = None
    cron: str | None = None
    timezone: str | None = None
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=20_000)
    acceptance: str | None = Field(default=None, max_length=20_000)
    kind: str | None = None
    enabled: bool | None = None
    gate_spec: str | None = None
    gate_code: str | None = None


def _stored_block(value: object) -> str | None:
    return json.dumps(value) if value is not None else None


def _check(db: Session, schedule: Schedule) -> None:
    """422 for an unknown project, a bad cron or an unknown timezone."""
    if db.get(Project, schedule.project_id) is None:
        raise HTTPException(status_code=422, detail="project not found")
    try:
        next_match(schedule.cron, schedule.timezone, utcnow())
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


def schedule_out(db: Session, schedule: Schedule) -> dict:
    firings = db.exec(
        select(ScheduleFiring)
        .where(ScheduleFiring.schedule_id == schedule.id)
        .order_by(col(ScheduleFiring.fired_at).desc())
    ).all()
    filed = next((f for f in firings if f.outcome == "filed"), None)
    last_run = None
    if filed is not None:
        story = db.get(Story, filed.story_id)
        last_run = {
            "fired_at": as_utc_iso(filed.fired_at),
            "story_id": filed.story_id,
            "outcome": story.status if story is not None else "deleted",
        }
    return {
        "id": schedule.id,
        "name": schedule.name,
        "project_id": schedule.project_id,
        "cron": schedule.cron,
        "timezone": schedule.timezone,
        "title": schedule.title,
        "description": schedule.description,
        "acceptance": schedule.acceptance,
        "kind": schedule.kind,
        "enabled": schedule.enabled,
        "input_block": json.loads(schedule.input_block) if schedule.input_block else None,
        "gate_spec": schedule.gate_spec,
        "gate_code": schedule.gate_code,
        "anchor_at": as_utc_iso(schedule.anchor_at),
        "created_at": as_utc_iso(schedule.created_at),
        "updated_at": as_utc_iso(schedule.updated_at),
        "next_run": (
            as_utc_iso(next_match(schedule.cron, schedule.timezone, schedule.anchor_at))
            if schedule.enabled
            else None
        ),
        "last_run": last_run,
        "skip_count": sum(1 for f in firings if f.outcome == "skipped"),
        "firings": [
            {
                "fired_at": as_utc_iso(f.fired_at),
                "outcome": f.outcome,
                "story_id": f.story_id,
                "reason": f.reason,
            }
            for f in firings[:FIRINGS_SHOWN]
        ],
    }


@router.get("")
def list_schedules(request: Request, project_id: str | None = None) -> list[dict]:
    with session_scope(request.app.state.engine) as db:
        query = select(Schedule).order_by(Schedule.name, Schedule.id)
        if project_id is not None:
            query = query.where(Schedule.project_id == project_id)
        return [schedule_out(db, s) for s in db.exec(query).all()]


@router.get("/{schedule_id}")
def get_schedule(schedule_id: str, request: Request) -> dict:
    with session_scope(request.app.state.engine) as db:
        schedule = db.get(Schedule, schedule_id)
        if schedule is None:
            raise HTTPException(status_code=404, detail="schedule not found")
        return schedule_out(db, schedule)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_human("create schedule", HINT))],
)
def create_schedule(payload: ScheduleCreate, request: Request) -> dict:
    with session_scope(request.app.state.engine) as db:
        schedule = Schedule(
            **payload.model_dump(exclude={"input_block"}),
            input_block=_stored_block(payload.input_block),
        )
        _check(db, schedule)
        db.add(schedule)
        db.flush()
        return schedule_out(db, schedule)


@router.patch(
    "/{schedule_id}",
    dependencies=[Depends(require_human("update schedule", HINT))],
)
def update_schedule(schedule_id: str, payload: ScheduleUpdate, request: Request) -> dict:
    with session_scope(request.app.state.engine) as db:
        schedule = db.get(Schedule, schedule_id)
        if schedule is None:
            raise HTTPException(status_code=404, detail="schedule not found")
        changes = payload.model_dump(exclude={"input_block"}, exclude_none=True)
        # nothing fires retroactively after a re-enable or a new cron or timezone
        if (
            (changes.get("enabled") and not schedule.enabled)
            or changes.get("cron", schedule.cron) != schedule.cron
            or changes.get("timezone", schedule.timezone) != schedule.timezone
        ):
            schedule.anchor_at = utcnow()
        for field, value in changes.items():
            setattr(schedule, field, value)
        # an explicit null clears the input block; an absent field keeps it
        if "input_block" in payload.model_fields_set:
            schedule.input_block = _stored_block(payload.input_block)
        _check(db, schedule)
        schedule.updated_at = utcnow()
        db.add(schedule)
        db.flush()
        return schedule_out(db, schedule)


@router.delete(
    "/{schedule_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_human("delete schedule", HINT))],
)
def delete_schedule(schedule_id: str, request: Request) -> Response:
    with session_scope(request.app.state.engine) as db:
        schedule = db.get(Schedule, schedule_id)
        if schedule is None:
            raise HTTPException(status_code=404, detail="schedule not found")
        # the firings go with the schedule; its stories keep their schedule_id
        for firing in db.exec(
            select(ScheduleFiring).where(ScheduleFiring.schedule_id == schedule_id)
        ).all():
            db.delete(firing)
        db.delete(schedule)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
