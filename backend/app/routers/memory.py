"""Memory routes (Postgres only). No request value is ever echoed or logged."""

from __future__ import annotations

from datetime import UTC, datetime
from datetime import date as date_
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, StringConstraints
from sqlmodel import Session, select

from .. import (
    memory,
    memory_batch,
    memory_brief,
    memory_contradictions,
    memory_export,
    memory_pack,
    memory_sources,
)
from ..auth import caller_role
from ..db import session_scope
from ..guardrails import secret_pattern_name
from ..memory_models import memory_facts, memory_texts
from ..models import Epic, Project, Story, utcnow
from ..my_work import build_my_work
from ..settings_store import load_settings
from .stories import _resolve_project_ref

NEEDS_POSTGRES = "Memory needs Postgres; this Fubala runs on SQLite."

Kind = Literal["owner_rule", "decision", "fact", "lesson", "open_point"]
Scope = Literal["general", "project", "epic"]
NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
FactText = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=memory.TEXT_LIMIT, pattern=r"\w")
]
Phrasing = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _strings(item)


async def _guard(request: Request) -> None:
    """501 off Postgres; then refuse secrets in any field. Runs before field
    validation and before any database call with the body."""
    if request.app.state.engine.dialect.name != "postgresql":
        raise HTTPException(status_code=501, detail=NEEDS_POSTGRES)
    try:
        body = await request.json()
    except ValueError:
        return
    for value in _strings(body):
        if name := secret_pattern_name(value):
            raise HTTPException(status_code=422, detail=f"refused: secret pattern {name}")
        if "\x00" in value:
            raise HTTPException(status_code=422, detail="refused: NUL character")


class _QuietRoute(APIRoute):
    """422 without the input: the default body echoes it, secrets included."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def quiet(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as e:
                detail = [{k: err[k] for k in ("loc", "msg", "type")} for err in e.errors()]
                return JSONResponse({"detail": detail}, status_code=422)

        return quiet


router = APIRouter(
    prefix="/memory", tags=["memory"], route_class=_QuietRoute, dependencies=[Depends(_guard)]
)


class Source(BaseModel):
    type: NonBlank
    id: str | None = None
    quote: str | None = None
    date: date_ | None = None
    value: str | int | float | bool | None = None  # the setting's value when recorded


class FactIn(BaseModel):
    by: NonBlank
    kind: Kind
    scope: Scope
    project: str | None = None
    epic: str | None = None
    text: FactText
    words: str = ""
    why: str = ""
    source: Source
    trust: Literal["owner", "coordinator", "pipeline", "outside"] | None = None
    valid_from: date_ | None = None
    carried_by: str | None = None
    tags: list[str] = []
    relation: (
        Annotated[str, StringConstraints(pattern=r"^(same|addition|(replaces|contradicts):.+)$")]
        | None
    ) = None


class StateIn(BaseModel):
    action: Literal["accept", "confirm", "doubt", "retire", "restore"]
    by: NonBlank
    reason: NonBlank
    quote: str | None = None
    date: date_ | None = None


class SettleIn(BaseModel):
    action: Literal["replace", "retire", "keep_both", "ask_owner"]
    loser: str | None = None
    by: NonBlank
    reason: NonBlank
    quote: str | None = None
    date: date_ | None = None


class SearchIn(BaseModel):
    phrasings: list[Phrasing] = Field(min_length=1, max_length=6)
    scope: Scope | None = None
    project: str | None = None
    epic: str | None = None
    kinds: list[Kind] | None = None
    since: datetime | None = None
    limit: int = Field(default=10, ge=1, le=50)
    sources: Literal["facts", "texts"] | None = None


class MigrateIn(BaseModel):
    project: NonBlank
    by: NonBlank
    mode: Literal["preview", "apply"]
    extra_tokens: int | None = Field(default=None, ge=1, le=10_000_000)


class AcceptRulesIn(BaseModel):
    project: NonBlank
    by: NonBlank
    list_id: NonBlank
    quote: NonBlank
    date: date_
    exceptions: list[str] = []
    also_accept: list[str] = []


def _privileged_project(conn, role: str, by: str, project: str) -> str:
    """The project's id; 403 unless a human or its coordinator asks."""
    with Session(bind=conn) as db:
        found, _ = _scope(db, project, None)
        project_id = found[0]
    if not memory.is_privileged(conn, role, by, "project", project_id, None):
        raise HTTPException(403, "needs a human or the project's coordinator")
    return project_id


@router.post("/migrate-brief")
def migrate_brief(payload: MigrateIn, request: Request) -> dict:
    apply = payload.mode == "apply"
    if payload.extra_tokens is not None and not apply:
        raise HTTPException(422, "extra_tokens goes with mode apply")
    engine = request.app.state.engine
    owner_name = load_settings(engine)["owner_name"] or ""
    role = caller_role(request)
    with memory.transaction(engine) as conn:
        return memory_brief.migrate(
            conn,
            project_id=_privileged_project(conn, role, payload.by, payload.project),
            by=payload.by,
            role=role,
            apply=apply,
            extra_tokens=payload.extra_tokens,
            owner_name=owner_name,
        )


@router.get("/owner-rules")
def list_owner_rules(request: Request, project: str) -> dict:
    with memory.transaction(request.app.state.engine) as conn:
        with Session(bind=conn) as db:
            found, _ = _scope(db, project, None)
        if not found:
            raise HTTPException(422, "Unknown or ambiguous project")
        return memory_brief.owner_rules(conn, found[0])


@router.post("/owner-rules/accept")
def accept_owner_rules(payload: AcceptRulesIn, request: Request) -> dict:
    role = caller_role(request)
    with memory.transaction(request.app.state.engine) as conn:
        return memory_brief.accept_owner_rules(
            conn,
            project_id=_privileged_project(conn, role, payload.by, payload.project),
            by=payload.by,
            role=role,
            list_id=payload.list_id,
            quote=payload.quote,
            day=payload.date.isoformat(),
            exceptions=payload.exceptions,
            also_accept=payload.also_accept,
        )


@router.post("/facts", status_code=201)
def remember_fact(payload: FactIn, request: Request, response: Response) -> dict:
    source = payload.source
    if source.type == "setting" and (
        source.id not in memory_sources.SETTING_KEYS or source.value is None
    ):
        raise HTTPException(422, "a setting source needs an allowed setting key as id and a value")
    with memory.transaction(request.app.state.engine) as conn:
        project_id = epic_id = None
        with Session(bind=conn) as db:
            if payload.scope == "project":
                if not (payload.project or "").strip():
                    raise HTTPException(422, "project scope needs a project")
                project_id = _scope(db, payload.project, None)[0][0]
            elif payload.scope == "epic":
                if not (payload.epic or "").strip():
                    raise HTTPException(422, "epic scope needs an existing epic")
                epic_id = _scope(db, None, payload.epic)[1][0]
        doc = payload.model_dump(
            mode="json",
            include={
                "text",
                "words",
                "why",
                "source",
                "trust",
                "valid_from",
                "carried_by",
                "tags",
            },
        )
        if doc["source"]["value"] is None:
            del doc["source"]["value"]
        result, fact = memory.remember(
            conn,
            role=caller_role(request),
            by=payload.by,
            kind=payload.kind,
            scope=payload.scope,
            project_id=project_id,
            epic_id=epic_id,
            doc=doc,
            relation=payload.relation,
        )
    if result == "renewed":
        response.status_code = 200
    return {"result": result, **fact}


@router.get("/facts/{fact_id}")
def get_fact(fact_id: str, request: Request) -> dict:
    with memory.transaction(request.app.state.engine) as conn:
        return memory.get_with_history(conn, fact_id)


@router.post("/facts/{fact_id}/state")
def set_fact_state(fact_id: str, payload: StateIn, request: Request) -> dict:
    with memory.transaction(request.app.state.engine) as conn:
        return memory.set_state(
            conn, fact_id, role=caller_role(request), **payload.model_dump(mode="json")
        )


@router.post("/contradictions/{contradiction_id}")
def settle_contradiction(contradiction_id: str, payload: SettleIn, request: Request) -> dict:
    with memory.transaction(request.app.state.engine) as conn:
        return memory_contradictions.settle(
            conn, contradiction_id, role=caller_role(request), **payload.model_dump(mode="json")
        )


@router.post("/search")
def search_memory(payload: SearchIn, request: Request) -> dict:
    # scope and kinds exist only on facts
    facts_only = bool(payload.scope or payload.kinds)
    if facts_only and payload.sources == "texts":
        raise HTTPException(422, "scope and kinds filter facts only, not texts")
    with memory.transaction(request.app.state.engine) as conn:
        columns = memory_facts.c
        filters, text_filters = [], []
        if payload.scope:
            filters.append(columns.scope == payload.scope)
        if payload.project:
            with Session(bind=conn) as db:
                found, _ = _scope(db, payload.project, None)
            if not found:
                raise HTTPException(422, "Unknown or ambiguous project")
            project_id = found[0]
            filters.append(columns.project_id == project_id)
            text_filters.append(memory.TEXT_PROJECT == project_id)
        if payload.epic:
            filters.append(columns.epic_id == payload.epic)
            text_filters.append(Story.epic_id == payload.epic)
        if payload.kinds:
            filters.append(columns.kind.in_(payload.kinds))
        if payload.since:
            since = payload.since
            if since.tzinfo is None:
                since = since.replace(tzinfo=UTC)
            filters.append(columns.updated_at >= since)
            text_filters.append(memory_texts.c.source_at >= since)
        hits = memory.search(
            conn,
            payload.phrasings,
            None if payload.sources == "texts" else filters,
            None if facts_only or payload.sources == "facts" else text_filters,
            payload.limit,
        )
    return {"hits": hits} if hits else {"hits": [], "answer": "not known"}


@router.get("/pack")
def get_start_pack(
    request: Request,
    project: str | None = None,
    epic: str | None = None,
    story: str | None = None,
    role: Literal["coordinator", "spec_writer", "coder", "reviewer"] = "coordinator",
    budget: Annotated[int | None, Query(ge=1, le=memory_pack.MAX_BUDGET)] = None,
) -> dict:
    budget = budget or memory_pack.DEFAULT_BUDGETS[role]
    project, epic, story = ((v or "").strip() for v in (project, epic, story))
    project_sent = bool(project)
    notices, story_text = [], ""
    found_project = found_epic = None
    coordinator = ""
    engine = request.app.state.engine
    # one block after the other: never two pool connections of its own
    with memory.transaction(engine) as conn:
        with Session(bind=conn) as db:

            if story:
                if row := None if "\x00" in story else db.get(Story, story):
                    project = project or (row.project_id or "").strip()
                    epic = epic or row.epic_id or ""
                    story_text = f"{row.title} {row.description} {row.acceptance}"
                else:
                    notices.append("Unknown story")
            if project:
                try:
                    found_project, _ = _scope(db, project, None)
                    coordinator = (db.get(Project, found_project[0]).coordinator or "").strip()
                except HTTPException:
                    if project_sent:
                        raise
                    notices.append("Unknown or ambiguous project")
            if epic:
                try:
                    _, found_epic = _scope(db, None, epic)
                except HTTPException:
                    notices.append("Unknown epic")
            enabled = db.exec(
                select(Project).where(Project.enabled).order_by(Project.name, Project.id)
            )
            projects = [(p.id, p.name) for p in enabled]
    items = []
    if role == "coordinator" and coordinator:
        with session_scope(engine) as db:
            items = _open_end_items(db, coordinator, found_project[0])
    with memory.transaction(engine) as conn:
        pack, tokens = memory_pack.build(
            conn,
            budget=budget,
            project=found_project,
            epic=found_epic,
            story_text=story_text,
            notices=notices,
            projects=projects,
            role=role,
            items=items,
            coordinator_set=bool(coordinator),
        )
    return {"pack": pack, "tokens": tokens, "budget": budget}


def _open_end_items(db: Session, coordinator: str, project_id: str) -> list[dict]:
    """The project's my_work items that the start pack lists as open ends."""
    return [
        item
        for item in build_my_work(db, coordinator, utcnow())["items"]
        if item["project_id"] == project_id
        and item["kind"] in ("not_live", "coordinator_task", "deliberate_fail")
    ]


def _scope(
    db: Session, project: str | None, epic: str | None
) -> tuple[tuple[str, str] | None, tuple[str, str] | None]:
    """(id, name) of `project` and `epic`; blank is absent. The one lookup of this
    file: its 422 never holds the value sent."""
    project, epic = (project or "").strip(), (epic or "").strip()
    found_project = found_epic = None
    if project:
        try:
            row = db.get(Project, _resolve_project_ref(db, project))
        except HTTPException as e:
            # without the quoted value; if it is not there, say nothing of the detail
            quoted = f' "{project}"'
            detail = "Unknown or ambiguous project"
            if quoted in e.detail:
                detail = e.detail.replace(quoted, "", 1)
            raise HTTPException(422, detail) from None
        found_project = (row.id, row.name)
    if epic:
        row = None if "\x00" in epic else db.get(Epic, epic)
        if row is None:
            raise HTTPException(422, "Unknown epic")
        found_epic = (row.id, row.title)
    return found_project, found_epic


@router.get("/export")
def export_memory(
    request: Request,
    project: str,
    epic: str | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Response:
    engine = request.app.state.engine
    at = memory_export.copy_time(engine)
    with memory.transaction(engine) as conn:
        with Session(bind=conn) as db:
            found_project, found_epic = _scope(db, project, epic)
            if not found_project:
                raise HTTPException(422, "Unknown or ambiguous project")
            coordinator = (db.get(Project, found_project[0]).coordinator or "").strip()
            items = []
            if coordinator and not offset:
                items = _open_end_items(db, coordinator, found_project[0])
        body = memory_export.export(
            conn,
            at=at,
            project=found_project,
            epic=found_epic,
            offset=offset,
            items=items,
            coordinator_set=bool(coordinator),
        )
    name = f"memory-{found_project[0][:8]}-{at:%Y%m%dT%H%M%SZ}.md"
    return Response(
        body,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="{name}"',
        },
    )


@router.get("/changes")
def memory_changes(
    request: Request,
    since: str,
    project: str | None = None,
    epic: str | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    try:
        start = datetime.fromisoformat(since)
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        start = start.astimezone(UTC)
    except (ValueError, OverflowError):
        raise HTTPException(
            422, "since must be an ISO 8601 time, for example 2026-12-28T14:00:00Z"
        ) from None
    engine = request.app.state.engine
    at = memory_export.copy_time(engine)
    with memory.transaction(engine) as conn:
        with Session(bind=conn) as db:
            found_project, found_epic = _scope(db, project, epic)
        result = memory_export.changes(
            conn,
            since=start,
            project_id=found_project[0] if found_project else None,
            epic_id=found_epic[0] if found_epic else None,
            offset=offset,
        )
    return {"time": None if offset else memory_export.stamp(at), **result}


@router.get("/batch")
def get_memory_batch(request: Request) -> dict:
    engine = request.app.state.engine
    return memory_batch.status(engine, load_settings(engine))
