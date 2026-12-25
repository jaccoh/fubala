"""Memory routes (Postgres only). No request value is ever echoed or logged."""

from __future__ import annotations

from datetime import UTC, datetime
from datetime import date as date_
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, StringConstraints
from sqlmodel import Session

from .. import memory
from ..auth import caller_role
from ..guardrails import secret_pattern_name
from ..memory_models import memory_facts
from ..models import Epic
from .stories import _resolve_project_ref

NEEDS_POSTGRES = "Memory needs Postgres; this Fubala runs on SQLite."

Kind = Literal["owner_rule", "decision", "fact", "lesson", "open_point"]
Scope = Literal["general", "project", "epic"]
NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
FactText = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=400, pattern=r"\w")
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
    relation: Annotated[str, StringConstraints(pattern=r"^(same|addition|replaces:.+)$")] | None = (
        None
    )


class StateIn(BaseModel):
    action: Literal["accept", "confirm", "doubt", "retire", "restore"]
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
    limit: int = Field(default=20, ge=1, le=50)


@router.post("/facts", status_code=201)
def remember_fact(payload: FactIn, request: Request, response: Response) -> dict:
    with memory.transaction(request.app.state.engine) as conn:
        project_id = epic_id = None
        with Session(bind=conn) as db:
            if payload.scope == "project":
                if not (payload.project or "").strip():
                    raise HTTPException(422, "project scope needs a project")
                project_id = _resolve_project_ref(db, payload.project)
            elif payload.scope == "epic":
                if not payload.epic or db.get(Epic, payload.epic) is None:
                    raise HTTPException(422, "epic scope needs an existing epic")
                epic_id = payload.epic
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


@router.post("/search")
def search_memory(payload: SearchIn, request: Request) -> dict:
    with memory.transaction(request.app.state.engine) as conn:
        columns = memory_facts.c
        filters = []
        if payload.scope:
            filters.append(columns.scope == payload.scope)
        if payload.project:
            with Session(bind=conn) as db:
                filters.append(columns.project_id == _resolve_project_ref(db, payload.project))
        if payload.epic:
            filters.append(columns.epic_id == payload.epic)
        if payload.kinds:
            filters.append(columns.kind.in_(payload.kinds))
        if payload.since:
            since = payload.since
            if since.tzinfo is None:
                since = since.replace(tzinfo=UTC)
            filters.append(columns.updated_at >= since)
        hits = memory.search(conn, payload.phrasings, filters, payload.limit)
    return {"hits": hits} if hits else {"hits": [], "answer": "not known"}
