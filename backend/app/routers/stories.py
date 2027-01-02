"""Story CRUD and guarded lifecycle actions.

Guardrails (Auto-Claude lessons):
- Transitions are action-oriented endpoints, not a free-form "set status" —
  invalid moves can't even be expressed, and the server still validates.
- The runner owns in_progress/review; humans own queue/approve/reject.
- `review -> done` only via /approve (the human gate); /reject sends the story
  back to queued with the reason fed into the next spec run.
- Stories are immutable while in flight (in_progress/review) and when done.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import anyio.from_thread
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import JSONResponse, StreamingResponse
from sqlmodel import Session, func, or_, select

from .. import (
    discards,
    finish,
    forge_errors,
    gate_decisions,
    post_merge,
    promote,
    review_freeze,
    review_trigger,
    unblock,
    wait_queue,
    workspaces,
)
from .. import refs as story_refs
from ..auth import (
    actor_fields,
    caller_role,
    require_human,
    require_human_or_coordinator,
    with_actor_role,
)
from ..coordinator_lines import gate_coordinator_lines
from ..db import session_scope
from ..event_data import read_event_data
from ..events import bus
from ..maintenance_epic import get_or_create_maintenance_epic
from ..models import (
    CLOSED_EPIC_STATUSES,
    SCOPE_VERDICTS_HUMAN_ONLY,
    DiscardRecord,
    Epic,
    EpicProject,
    Project,
    ProjectDelivery,
    Repo,
    ReviewCycle,
    Story,
    StoryEvent,
    StoryExecution,
    StoryGate,
    StoryKind,
    StoryNote,
    StoryStatus,
    effective_execution,
    effective_gate,
    effective_tier,
    planned_epic_blocks_queue,
    utcnow,
)
from ..my_work import may_drop_ask, unfinished_owner_ask
from ..registry import UnknownModelError
from ..review_guard import refuse_agent_on_cycle
from ..runner import (
    LandParked,
    _apply_spec_budget,
    _approved_files_note,
    _finish_merged_pull,
    _land_after_stamp,
    _land_conflict_gate,
    _land_local_merge,
    _landing_publish,
    _latest_note_value,
    _park_landing,
    _settle_unproven,
    provides_of,
    queued_pickup_order,
    record_event,
    story_payload,
)
from ..schemas import (
    ASK_FIELDS,
    ERROR_START,
    AcceptBody,
    ApproveBody,
    AskFulfil,
    BlockingStory,
    CancelBody,
    CloseNoCodeBody,
    CompleteBody,
    ConfirmLandedBody,
    DeclineBody,
    DiscardBody,
    DiscardOut,
    DropAsk,
    EvidenceOut,
    GateDecisionOut,
    LiveWhenBody,
    MergeIntoBody,
    ProposalDeclineBody,
    ProposalReleaseBody,
    RejectBody,
    ReSpecBody,
    RetryBody,
    RetryLandBody,
    StoryCompactDiffstat,
    StoryCompactEvent,
    StoryCompactOut,
    StoryCompactVerify,
    StoryCreate,
    StoryDetailOut,
    StoryEventOut,
    StoryLightOut,
    StoryNoteCreate,
    StoryNoteOut,
    StoryOut,
    StoryTaskOut,
    StoryUpdate,
    SupersedeBody,
    TaskCreate,
    UnqueueBody,
    VetoBody,
    apply_ask_fields,
    as_utc_iso,
    one_line_or_400,
)
from ..settings_store import load_settings
from ..story_light import light_options, light_row
from ..target_branch import epic_targets, project_root_or_default, story_target_branch
from ..verify_counts import parse_summaries

router = APIRouter(prefix="/stories", tags=["stories"])

log = logging.getLogger(__name__)

UNREFINED_DETAIL = "story is unrefined: the project coordinator must accept it first"
PROPOSAL_DETAIL = "story is a proposal: only the owner can release it"
PARKED_DETAIL = (
    "story is parked with unmerged work: call retry_story first "
    "(stage human_review allows a deliberate approve)"
)
EDITABLE_STATUSES = {
    StoryStatus.BACKLOG,
    StoryStatus.QUEUED,
    StoryStatus.FAILED,
    StoryStatus.BLOCKED,
}


def _resolve_project_ref(db, value: str) -> str:
    """Match a project id, id prefix (8+ chars) or name, like the MCP tool; never guess."""
    projects = db.exec(select(Project)).all()
    wanted = value.strip()

    def options(found) -> str:
        return "; ".join(f"{p.name} ({p.id})" for p in found)

    def pick(found, what: str):
        if len(found) == 1:
            return found[0].id
        if len(found) > 1:
            raise HTTPException(
                status_code=422,
                detail=f'project {what} "{wanted}" is ambiguous, one of: {options(found)}',
            )
        return None

    for p in projects:
        if p.id == wanted:
            return p.id
    if len(wanted) >= 8:
        found = pick([p for p in projects if p.id.startswith(wanted)], "id prefix")
        if found:
            return found
    found = pick([p for p in projects if p.name == wanted], "name")
    if found:
        return found
    found = pick([p for p in projects if p.name.lower() == wanted.lower()], "name")
    if found:
        return found
    raise HTTPException(
        status_code=422,
        detail=f'project "{wanted}" not found, pass one of: {options(projects)}',
    )


def _validate_dependencies(db, story_id: str | None, depends_on: list[str]) -> None:
    """Dependencies must exist, not include self, and not form a cycle."""
    import json as _json

    seen = set(depends_on)
    if story_id and story_id in seen:
        raise HTTPException(status_code=400, detail="a story cannot depend on itself")
    for dep_id in depends_on:
        dep = db.get(Story, dep_id)
        if dep is None:
            raise HTTPException(status_code=400, detail=f"unknown dependency: {dep_id}")
    # walk the graph from each dependency; hitting ourselves = a cycle
    stack = list(depends_on)
    visited: set[str] = set()
    while stack:
        current_id = stack.pop()
        if current_id in visited:
            continue
        visited.add(current_id)
        current = db.get(Story, current_id)
        if current is None:
            continue
        for nxt in _json.loads(current.depends_on or "[]"):
            if story_id and nxt == story_id:
                raise HTTPException(
                    status_code=400,
                    detail="dependency cycle: this story is (transitively) blocked by itself",
                )
            stack.append(nxt)


def _validate_refs(db, own_project_id: str | None, refs: list[str]) -> list[str]:
    try:
        return story_refs.validate(db, own_project_id, refs)
    except story_refs.RefError as e:
        raise HTTPException(status_code=422, detail=str(e)) from None


def story_project_root(engine, project_id: str | None) -> str | None:
    """The git root a story's worktree lives in: the owning project's root
    when the project exists and has one, otherwise the global `project_root`
    setting (also the fallback for a deleted project or an empty root).

    Pure root resolution only — deliberately no HTTP semantics, so callers
    keep deciding for themselves what "no root" means (the detail view
    tolerates it silently, /diff and approve 404/409 on it)."""
    with Session(engine) as db:
        project = db.get(Project, project_id) if project_id else None
    # the closed session still has its bind, so only one connection is held at a time
    return project_root_or_default(db, project)


def _execution_rejected(value: str) -> str:
    return (
        f"execution must be one of {list(StoryExecution.SETTABLE)}; "
        "external execution was removed"
    )


def _get_story(db: Session, story_id: str) -> Story:
    story = db.get(Story, story_id)
    if story is None:
        raise HTTPException(status_code=404, detail="story not found")
    return story


TASK_NO_PIPELINE = "tasks have no pipeline; close with complete_story"


def _refuse_task(story: Story) -> None:
    if story.kind == StoryKind.TASK:
        raise HTTPException(status_code=409, detail=TASK_NO_PIPELINE)


def _tasks_of(db: Session, story_id: str) -> list[StoryTaskOut]:
    rows = db.exec(
        select(Story).where(Story.parent_story_id == story_id).order_by(Story.created_at)
    ).all()
    return [
        StoryTaskOut(id=t.id, title=t.title, status=t.status, assignee=t.assignee, due=t.due)
        for t in rows
    ]


def _resolve_model_or_400(request: Request, model: str) -> str:
    try:
        request.app.state.registry.resolve(model)
    except UnknownModelError:
        raise HTTPException(status_code=400, detail=f"unknown model: {model}") from None
    return model


def _story_out(
    story: Story,
    project_executor: str | None = None,
    target_branch: str | None = None,
) -> StoryOut:
    # story_payload decodes the depends_on JSON string for us; pass the
    # project executor so `execution` comes out as the effective value.
    # `branch` follows the _annotate precedent: mutate after construction,
    # because story_payload (the SSE builder) never carries it. A story still
    # in the create window (worktree exists, base_ref not yet pinned) stays None — the
    # branch cannot be assumed to exist yet.
    out = StoryOut(**story_payload(story, project_executor))
    if story.base_ref:
        out.branch = f"fubala/{story.id}"
    out.target_branch = target_branch
    return out


def _project_executor(db: Session, story: Story) -> str | None:
    """The owning project's executor, for stories that inherit (NULL)."""
    if story.project_id is None:
        return None
    project = db.get(Project, story.project_id)
    return (project.executor or StoryExecution.INTERNAL) if project else None


def _effective_out(db: Session, story: Story) -> StoryOut:
    return _story_out(story, _project_executor(db, story), story_target_branch(db, story))


def _queue_annotations(db: Session) -> tuple[dict[str, int], int]:
    """(positions, busy_slots) for the queue annotations.

    Positions come from `queued_pickup_order` — the same fair_order_key the
    scheduler's `_tick` sorts queued candidates with — so the number the
    board shows is the number the runner honours. deps-blocked or external
    queued stories simply don't appear in the map and stay None.
    `waiting_behind` counts internal stories holding a slot right now."""
    positions = {
        story.id: index
        for index, story in enumerate(queued_pickup_order(db), start=1)
    }
    busy = len(
        db.exec(
            select(Story.id).where(
                Story.status.in_(
                    [
                        StoryStatus.IN_PROGRESS,
                        StoryStatus.EXECUTING,
                        StoryStatus.AI_REVIEW,
                    ]
                ),
                or_(
                    Story.execution.is_(None),
                    Story.execution == StoryExecution.INTERNAL,
                ),
            )
        ).all()
    )
    return positions, busy


def _annotate(
    out: StoryOut | StoryLightOut, positions: dict[str, int], busy: int
) -> StoryOut | StoryLightOut:
    """Fill queue_position/waiting_behind; leave None for non-queued stories
    (SSE payloads from story_payload never carry these fields, so the
    frontend guards on null)."""
    if out.status == StoryStatus.QUEUED:
        out.queue_position = positions.get(out.id)
        out.waiting_behind = busy
    return out


def _running_tools(db: Session, story_ids: list[str]) -> dict[str, list[dict]]:
    """Open tool calls per executing story (one query): the tool_started events
    after the latest round event that have no tool_finished, oldest first."""
    if not story_ids:
        return {}
    rows = db.exec(
        select(StoryEvent.story_id, StoryEvent.kind, StoryEvent.data)
        .where(StoryEvent.story_id.in_(story_ids))
        .where(StoryEvent.kind.in_(("round", "tool_started", "tool_finished")))
        .order_by(StoryEvent.id)
    ).all()
    open_calls: dict[str, dict[str, dict]] = {}
    for sid, kind, raw in rows:
        calls = open_calls.setdefault(sid, {})
        if kind == "round":
            calls.clear()
            continue
        try:
            data = json.loads(raw or "{}")
        except ValueError:
            continue
        call_id = data.get("call_id")
        if not call_id:
            continue
        if kind == "tool_started":
            calls[call_id] = {
                "call_id": call_id,
                "name": data.get("name", ""),
                "args": data.get("args", ""),
                "started_at": data.get("started_at", ""),
                "timeout_s": data.get("timeout_s"),
            }
        else:
            calls.pop(call_id, None)
    return {
        sid: sorted(calls.values(), key=lambda t: t["started_at"])
        for sid, calls in open_calls.items()
        if calls
    }


def _commit_and_publish(db: Session, story: Story, kind: str, data: dict) -> StoryOut:
    """Record an event, commit it, then publish the snapshot on the bus.

    The publish happens *after* `db.commit()`: a subscriber (board SSE, MCP
    wait_for_story) must never observe a status that a later rollback undoes —
    that was the phantom-status bug. The outer `session_scope` commit on exit
    is then a harmless no-op, and exceptions still roll back cleanly.
    """
    record_event(db, story.id, kind, data)
    story.updated_at = utcnow()
    db.add(story)
    # every approve/land/merge path that sets DONE commits through here
    resumed = (
        unblock.resume_blocked_dependents(db, story)
        if kind == "status" and story.status == StoryStatus.DONE
        else []
    )
    if kind == "status" and story.status == StoryStatus.DONE:
        post_merge.mark_pending(db, story)
    promoted = (
        promote.on_story_done(db, story)
        if kind == "status" and story.status == StoryStatus.DONE
        else None
    )
    target = story_target_branch(db, story)
    db.commit()
    promote.delete_after_close(db, promoted)
    if kind == "status" and story.status == StoryStatus.DONE and not target:
        review_trigger.mark_dirty(story.project_id)
    project_executor = _project_executor(db, story)
    out = _story_out(story, project_executor, target)
    payload = story_payload(story, project_executor)
    bus.publish("story", {"story": payload})
    unblock.publish(resumed)
    return out


@router.post("", response_model=StoryOut, status_code=status.HTTP_201_CREATED)
def create_story(payload: StoryCreate, request: Request) -> StoryOut:
    """Model may be explicit; otherwise the default model (stamped at pickup if none)."""
    if payload.skill is not None:
        raise HTTPException(
            status_code=400, detail="skill routing was removed; pass model or omit it"
        )
    if payload.model is not None:
        model: str | None = _resolve_model_or_400(request, payload.model)
    else:
        default = request.app.state.registry.story_default_model(
            load_settings(request.app.state.engine)
        )
        model = _resolve_model_or_400(request, default) if default is not None else None
    from ..models import Epic, EpicProject, Project

    if payload.project is not None and payload.project_id is not None:
        raise HTTPException(status_code=422, detail="pass project or project_id, not both")
    with session_scope(request.app.state.engine) as db:
        if payload.project is not None:
            payload.project_id = _resolve_project_ref(db, payload.project)
        project = None
        project_gates = ("human", "human")
        coordinator = ""
        if payload.project_id is None:
            all_projects = db.exec(select(Project)).all()
            if len(all_projects) == 1:
                payload.project_id = all_projects[0].id
            if len(all_projects) >= 2:
                options = "; ".join(f"{p.name} ({p.id})" for p in all_projects)
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "multiple projects configured: pass project_id to choose "
                        f"one of: {options}"
                    ),
                )
        if payload.project_id is not None:
            project = db.get(Project, payload.project_id)
            if project is None:
                raise HTTPException(status_code=400, detail="unknown project")
            # captured as plain values: the Project object is bound to this
            # session and expires with it, while the Story below is created
            # in a separate session_scope block
            project_gates = (project.default_gate_spec, project.default_gate_code)
            coordinator = project.coordinator or ""
        epic_status = None
        epic_title = None
        epic_defaulted = False
        if payload.epic_id is not None:
            epic = db.get(Epic, payload.epic_id)
            if epic is None:
                raise HTTPException(status_code=400, detail="unknown epic")
            epic_status = epic.status
            epic_title = epic.title
        if payload.depends_on:
            _validate_dependencies(db, None, payload.depends_on)
        for dep_id in payload.depends_on:
            dep = db.get(Story, dep_id)
            if dep is not None and dep.kind == StoryKind.PREP:
                payload.refs = [*payload.refs, f"story:{dep_id}"]
        payload.refs = _validate_refs(db, payload.project_id, payload.refs)
        if payload.proposal is not None:
            for unlock_id in payload.proposal.unlocks:
                if db.get(Story, unlock_id) is None:
                    raise HTTPException(
                        status_code=422, detail=f"unknown unlocked story: {unlock_id}"
                    )
        warnings = story_refs.size_warnings(
            db, payload.refs, load_settings(request.app.state.engine)["ref_file_cap_bytes"]
        ) + story_refs.unreadable_ref_warnings(db, payload.refs)
        project = None  # expires with the session; gates already captured

    if payload.execution is not None and payload.execution not in StoryExecution.SETTABLE:
        raise HTTPException(
            status_code=400,
            detail=_execution_rejected(payload.execution),
        )
    if payload.kind not in StoryKind.ALL:
        raise HTTPException(
            status_code=400,
            detail=f"kind must be one of {list(StoryKind.ALL)}",
        )

    new_status = StoryStatus.BACKLOG
    if coordinator.strip() and (
        payload.status == StoryStatus.UNREFINED
        or (
            payload.filed_by is not None
            and payload.filed_by.strip().casefold() != coordinator.strip().casefold()
        )
    ):
        new_status = StoryStatus.UNREFINED

    tier = 3 if payload.proposal is not None else payload.tier or 1
    tier_reason = payload.tier_reason or "not stated"
    if payload.tier is None and caller_role(request) == "human":
        tier_reason = "created by a human"
    tier_decided_by = None
    # a closed epic never refuses a new story; it only raises the tier to 2
    if epic_status in CLOSED_EPIC_STATUSES and tier < 2:
        tier = 2
        tier_reason = (
            f"new story in closed epic {payload.epic_id} ({epic_status}): {tier_reason}"
        )
    if tier == 2:
        if effective_tier(tier, coordinator) == 3:
            tier = 3
            tier_reason = f"tier 2 without project coordinator: {tier_reason}"
        elif (payload.filed_by or "").strip().casefold() == coordinator.strip().casefold():
            tier_decided_by = coordinator
        else:
            new_status = StoryStatus.UNREFINED
    if tier == 3:
        new_status = StoryStatus.PROPOSED

    with session_scope(request.app.state.engine) as db:
        if payload.project_id is not None:
            if payload.epic_id is None:
                payload.epic_id, epic_title = get_or_create_maintenance_epic(
                    db.connection(), payload.project_id
                )
                epic_defaulted = True
            elif (
                db.exec(
                    select(EpicProject).where(
                        EpicProject.epic_id == payload.epic_id,
                        EpicProject.project_id == payload.project_id,
                    )
                ).first()
                is None
            ):
                top = db.exec(
                    select(func.max(EpicProject.rank)).where(
                        EpicProject.project_id == payload.project_id
                    )
                ).one()
                db.add(
                    EpicProject(
                        epic_id=payload.epic_id,
                        project_id=payload.project_id,
                        rank=(top or 0) + 1,
                    )
                )
        story = Story(
            status=new_status,
            filed_by=payload.filed_by,
            tier=tier,
            tier_reason=tier_reason,
            tier_decided_by=tier_decided_by,
            proposal_grows=payload.proposal.grows if payload.proposal else None,
            proposal_why=payload.proposal.why if payload.proposal else None,
            proposal_unlocks=(
                json.dumps(payload.proposal.unlocks) if payload.proposal else None
            ),
            title=payload.title,
            description=payload.description,
            acceptance=payload.acceptance,
            model=model,
            skill=None,
            execution=payload.execution,
            kind=payload.kind,
            # gates resolve payload -> project default -> human and are
            # stamped as concrete values, so a later project-level flip can
            # never retro-actively change an existing story's gate
            gate_spec=effective_gate(payload.gate_spec, project_gates[0]),
            gate_code=effective_gate(payload.gate_code, project_gates[1]),
            project_id=payload.project_id,
            epic_id=payload.epic_id,
            depends_on=json.dumps(payload.depends_on),
            refs=json.dumps(payload.refs),
            max_tool_calls=payload.max_tool_calls,
            priority=payload.priority,
            change_type=payload.change_type,
            created_by="local",
        )
        apply_ask_fields(story, payload)
        db.add(story)
        db.flush()
        out = _commit_and_publish(
            db, story, "created", {"title": story.title, "status": new_status, "tier": tier}
        )
        out.warnings = warnings
        out.epic_title = epic_title
        out.epic_defaulted = epic_defaulted
        return out


@router.post("/tasks", response_model=StoryOut, status_code=status.HTTP_201_CREATED)
def create_task(payload: TaskCreate, request: Request) -> StoryOut:
    """Coordinator-only work: a backlog story of kind task, no pipeline."""
    with session_scope(request.app.state.engine) as db:
        parent = None
        if payload.parent_story is not None:
            parent = db.get(Story, payload.parent_story)
            if parent is None:
                raise HTTPException(status_code=404, detail="parent story not found")
        project_id = None
        if payload.project is not None:
            project_id = _resolve_project_ref(db, payload.project)
        if parent is not None:
            if project_id is not None and project_id != parent.project_id:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"project {project_id} differs from the parent's project "
                        f"{parent.project_id}"
                    ),
                )
            project_id = parent.project_id
        if project_id is None:
            raise HTTPException(
                status_code=422, detail="project is required without a parent story"
            )
        project = db.get(Project, project_id)
        if project is None:
            raise HTTPException(status_code=422, detail="unknown project")
        epic_id = payload.epic or (parent.epic_id if parent is not None else None)
        if not epic_id:
            raise HTTPException(status_code=422, detail="epic is required: none could be resolved")
        epic = db.get(Epic, epic_id)
        if epic is None:
            raise HTTPException(status_code=422, detail=f"unknown epic {epic_id}")
        if (
            db.exec(
                select(EpicProject).where(
                    EpicProject.epic_id == epic_id, EpicProject.project_id == project_id
                )
            ).first()
            is None
        ):
            top = db.exec(
                select(func.max(EpicProject.rank)).where(EpicProject.project_id == project_id)
            ).one()
            db.add(EpicProject(epic_id=epic_id, project_id=project_id, rank=(top or 0) + 1))
        story = Story(
            status=StoryStatus.BACKLOG,
            kind=StoryKind.TASK,
            title=payload.title,
            description=payload.description,
            project_id=project_id,
            epic_id=epic_id,
            parent_story_id=parent.id if parent is not None else None,
            due=payload.due,
            assignee=(
                (payload.assignee or "").strip()
                or (project.coordinator or "").strip()
                or "owner"
            ),
            gate_spec=effective_gate(None, project.default_gate_spec),
            gate_code=effective_gate(None, project.default_gate_code),
            created_by="local",
        )
        db.add(story)
        db.flush()
        return _commit_and_publish(
            db, story, "created",
            {"title": story.title, "status": story.status, "kind": StoryKind.TASK},
        )


@router.post("/{story_id}/complete", response_model=StoryOut)
def complete_story(story_id: str, payload: CompleteBody, request: Request) -> StoryOut:
    """Close an open task; the note is the closing evidence."""
    from ..guardrails import redact_secrets

    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        if story.kind != StoryKind.TASK:
            raise HTTPException(status_code=409, detail="only tasks can be completed")
        note = redact_secrets(payload.note or "").strip()
        if not note:
            raise HTTPException(status_code=422, detail="a closing note is required")
        if story.status != StoryStatus.BACKLOG:
            raise HTTPException(
                status_code=409,
                detail=f"only an open task can be completed (task is {story.status})",
            )
        db.add(StoryNote(story_id=story.id, body=note, author="local"))
        finish.set_final(db, story, StoryStatus.DONE)
        return _commit_and_publish(
            db, story, "status", {"from": StoryStatus.BACKLOG, "to": StoryStatus.DONE}
        )


# the `merged` filter value -> the merged_state values it takes; "unmerged"
# includes not_checked so that unproven code is never hidden
MERGED_FILTERS = {
    **{state: (state,) for state in ("yes", "no", "discarded", "no_code", "not_checked")},
    "unmerged": ("no", "discarded", "not_checked"),
}


def _merged_only(stories: list[Story], merged: str | None) -> list[Story]:
    """The stories the `merged` list filter keeps; all of them without one."""
    if merged is None:
        return stories
    wanted = MERGED_FILTERS[merged]
    return [s for s in stories if finish.merged_state(s) in wanted]


def _annotate_list(
    db: Session, stories: list[Story], outs: list[StoryOut] | list[StoryLightOut]
) -> None:
    """Fill the queue annotations and running tools of a list's built rows."""
    positions: dict[str, int] = {}
    busy = 0
    if any(s.status == StoryStatus.QUEUED for s in stories):
        positions, busy = _queue_annotations(db)
    running = _running_tools(db, [s.id for s in stories if s.status == StoryStatus.EXECUTING])
    for out in outs:
        _annotate(out, positions, busy)
        out.running_tools = running.get(out.id, [])


@router.get("", response_model=list[StoryOut])
def list_stories(
    request: Request,
    status_filter: str | None = None,
    status: str | None = None,
    project: str | None = None,
    updated_since: str | None = None,
    merged: str | None = None,
    view: Literal["full", "light"] = "full",
) -> list[StoryOut] | Response:
    # `status` is an alias of `status_filter` (it used to be silently ignored)
    status_filter = status_filter if status_filter is not None else status
    if merged is not None and merged not in MERGED_FILTERS:
        raise HTTPException(status_code=400, detail=f"unknown merged: {merged}")
    since = None
    if updated_since is not None:
        try:
            since = datetime.fromisoformat(updated_since)
        except ValueError:
            raise HTTPException(
                status_code=400, detail=f"invalid updated_since: {updated_since}"
            ) from None
        if since.tzinfo is not None:
            since = since.astimezone(UTC).replace(tzinfo=None)
    with session_scope(request.app.state.engine) as db:
        columns = [Story]
        if view == "light":
            columns.append(func.substr(Story.error, 1, ERROR_START))
        query = select(*columns).order_by(Story.updated_at.desc())
        if status_filter is not None:
            if status_filter not in StoryStatus.ALL:
                raise HTTPException(status_code=400, detail=f"unknown status: {status_filter}")
            query = query.where(Story.status == status_filter)
            if status_filter == StoryStatus.WAITING:
                query = query.order_by(None).order_by(Story.wait_until, Story.updated_at.desc())
        if project is not None:
            query = query.where(Story.project_id == project)
        if since is not None:
            query = query.where(Story.updated_at > since)
        if view == "light":
            # bypasses response_model, like view=compact on the detail route
            return JSONResponse(_light_list(db, query, merged))
        stories = _merged_only(db.exec(query).all(), merged)
        targets = epic_targets(db)
        outs = [
            _story_out(s, _project_executor(db, s), targets.get(s.epic_id)) for s in stories
        ]
        _annotate_list(db, stories, outs)
        if any(s.status == StoryStatus.QUEUED for s in stories):
            cycles = review_freeze.frozen_project_cycles(db)
            by_id = {s.id: s for s in stories}
            for out in outs:
                if out.status == StoryStatus.QUEUED:
                    out.freeze_reason = review_freeze.freeze_reason(db, by_id[out.id], cycles)
        return outs


def _light_list(db: Session, query, merged: str | None) -> list[dict]:
    """The `view=light` rows of the list `query`: null fields and an empty
    `running_tools` left out, no freeze_reason."""
    rows = db.exec(
        query.options(light_options())
    ).all()
    errors = {story.id: error for story, error in rows}
    stories = _merged_only([story for story, _ in rows], merged)
    executors = dict(db.exec(select(Project.id, Project.executor)).all())
    outs = []
    for story in stories:
        executor = None
        if story.project_id in executors:
            executor = executors[story.project_id] or StoryExecution.INTERNAL
        outs.append(light_row(story, errors[story.id], executor))
    _annotate_list(db, stories, outs)
    return [
        {
            key: value
            for key, value in out.model_dump(mode="json").items()
            if value is not None and not (key == "running_tools" and not value)
        }
        for out in outs
    ]


# -- registered before /{story_id} so "events" is not captured as an id --


WAIT_EVENT_KINDS = (
    "gate",
    "failed_deliberate",
    "failed",
    "landing",
    "done",
    "train_red",
    "intake",
    "post_merge_red",
)
_WAIT_RECHECK_S = 5.0


def _wait_event(db: Session, row: StoryEvent, story: Story) -> dict | None:
    """Map a StoryEvent row to a wait_for_events entry, or None when it is
    not something a waiting agent cares about."""
    data = json.loads(row.data or "{}")
    stage = None
    reason = None
    if row.kind == "train_red":
        kind = "train_red"
        reason = data.get("reason")
    elif row.kind == "post_merge_red":
        kind = "post_merge_red"
        reason = data.get("reason")
    elif row.kind == "status":
        to = data.get("to")
        if to == StoryStatus.HUMAN_REVIEW:
            kind = "gate"
            approved = db.exec(
                select(StoryEvent.id).where(
                    StoryEvent.story_id == story.id, StoryEvent.kind == "spec_approved"
                )
            ).first()
            stage = "code" if approved is not None else "spec"
            reason = (data.get("error") or "")[:200] or None
        elif to == StoryStatus.FAILED:
            kind = "failed_deliberate" if story.fail_kind == "deliberate" else "failed"
            reason = (story.error or "")[:200] or None
        elif to == StoryStatus.LANDING:
            kind = "landing"
        elif to == StoryStatus.DONE:
            kind = "done"
        else:
            return None
    elif row.kind == "created" and data.get("status") == StoryStatus.UNREFINED:
        kind = "intake"
    else:
        return None
    entry = {
        "id": row.id,
        "story_id": story.id,
        "title": story.title,
        "project_id": story.project_id,
        "kind": kind,
        "stage": stage,
        "reason": reason,
    }
    if kind == "intake":
        entry["filed_by"] = story.filed_by
    if kind in ("failed", "failed_deliberate"):
        cycle_id = db.exec(
            select(ReviewCycle.id).where(
                ReviewCycle.review_story_id == story.id, ReviewCycle.status == "open"
            )
        ).first()
        if cycle_id is not None:
            entry["review_cycle"] = cycle_id
    return entry


def _max_event_id(engine) -> int:
    with session_scope(engine) as db:
        return db.exec(select(func.max(StoryEvent.id))).one() or 0


def _scan_events(
    engine, cursor: int, project: str | None, kinds: set[str]
) -> tuple[list[dict], int]:
    """Matching events with id > cursor, and the max id scanned (the cursor
    advances past rows that do not match, so they are not scanned again)."""
    with session_scope(engine) as db:
        # fix the scan's upper bound first: a row saved after this point is
        # left for the next scan instead of being skipped by the cursor
        last = db.exec(select(func.max(StoryEvent.id))).one() or 0
        rows = db.exec(
            select(StoryEvent, Story)
            .join(Story, Story.id == StoryEvent.story_id)
            .where(
                StoryEvent.id > cursor,
                StoryEvent.id <= last,
                StoryEvent.kind.in_(("status", "train_red", "post_merge_red", "created")),
            )
            .order_by(StoryEvent.id)
        ).all()
        events = []
        for row, story in rows:
            if project is not None and story.project_id != project:
                continue
            event = _wait_event(db, row, story)
            if event is not None and event["kind"] in kinds:
                events.append(event)
        return events, max(cursor, last)


@router.get("/wait-for-events")
async def wait_for_events(
    request: Request,
    project: str | None = None,
    kinds: str | None = None,
    since_cursor: int | None = None,
    timeout_s: int = Query(default=1500, ge=0, le=1500),
) -> dict:
    """Long-poll: return as soon as a story reaches a gate (`reason` carries
    the story's error, if any), fails, lands, is
    done, its train batch turns red or a post-merge check
    on the default branch turns red; an empty list at the timeout. Pass the
    returned cursor back so nothing is missed or seen twice."""
    wanted = set(WAIT_EVENT_KINDS)
    if kinds:
        wanted = {k.strip() for k in kinds.split(",") if k.strip()}
        unknown = wanted - set(WAIT_EVENT_KINDS)
        if unknown:
            raise HTTPException(
                status_code=400, detail=f"unknown kinds: {', '.join(sorted(unknown))}"
            )
    engine = request.app.state.engine
    # subscribe BEFORE the first query: an event between the two still wakes us
    queue = await bus.subscribe()
    try:
        # every query in a worker thread: a busy pool must not block the
        # loop, and no session is held across the waits below
        if since_cursor is None:
            since_cursor = await asyncio.to_thread(_max_event_id, engine)
        cursor = since_cursor
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while True:
            events, cursor = await asyncio.to_thread(
                _scan_events, engine, cursor, project, wanted
            )
            remaining = deadline - loop.time()
            if events or remaining <= 0:
                return {"events": events, "cursor": cursor}
            # the bus only wakes us; the DB is the truth. Some writers (the
            # merge train) save events without publishing, hence the recheck.
            try:
                await asyncio.wait_for(queue.get(), min(remaining, _WAIT_RECHECK_S))
            except TimeoutError:
                pass
            while not queue.empty():
                queue.get_nowait()
    finally:
        bus.unsubscribe(queue)


@router.get("/events")
async def story_events(request: Request) -> StreamingResponse:
    queue = await bus.subscribe()

    async def stream():
        try:
            while True:
                message = await queue.get()
                parsed = json.loads(message)
                kind = parsed["kind"]
                data = json.dumps(parsed["data"])
                yield f"event: {kind}\ndata: {data}\n\n"
        except asyncio.CancelledError:
            raise
        finally:
            bus.unsubscribe(queue)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post(
    "/{story_id}/notes", status_code=status.HTTP_201_CREATED, response_model=StoryNoteOut
)
def add_story_note(story_id: str, payload: StoryNoteCreate, request: Request) -> StoryNoteOut:
    """Append a work-log note (append-only: no update/delete routes exist).
    Notes are operator/agent-authored resumable state; events stay the
    system's record. Redacted first; hard byte cap after redaction.

    `as_feedback: true` additionally records a reason-shaped note event
    (`{"reason": ..., "by": ...}`) so the operator can steer the next spec or
    coder run without going through reject — the spec and coder prompts both
    pick reason events up (and fall back to the newest local note)."""
    from ..guardrails import redact_secrets

    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        redacted = redact_secrets(payload.body).strip()
        if not redacted:
            raise HTTPException(status_code=400, detail="note body is empty after redaction")
        if len(redacted.encode("utf-8")) > 8192:
            raise HTTPException(
                status_code=400,
                detail="note exceeds 8192 bytes (counted after secret redaction)",
            )
        note = StoryNote(story_id=story.id, body=redacted, author=payload.author or "local")
        db.add(note)
        db.flush()
        out = StoryNoteOut.model_validate(note, from_attributes=True)
        story.updated_at = utcnow()
        db.add(story)
        record_event(db, story_id, "note", {"author": out.author, "preview": redacted[:120]})
        if payload.as_feedback:
            record_event(
                db, story_id, "note",
                {"reason": redacted, "by": out.author,
                 "as_feedback": True, "note_id": out.id},
            )
        note_payload = {
            "id": out.id, "story_id": out.story_id, "body": out.body,
            "author": out.author, "created_at": as_utc_iso(out.created_at),
        }
        db.commit()
    # publish after commit so refetching consumers see the row
    bus.publish("story_note", {"story_id": story_id, "note": note_payload})
    return out


def _compact_verify(verify: dict | None) -> StoryCompactVerify | None:
    """verify_result (or evidence.verify) reduced to counts, exit code and the
    last 30 output lines."""
    if not isinstance(verify, dict):
        return None
    output = verify.get("output") or ""
    counts = verify.get("counts")
    if not isinstance(counts, dict) and output:
        counts = parse_summaries(output)
    totals = counts.get("totals", counts) if isinstance(counts, dict) else None
    if not isinstance(totals, dict):
        totals = None
    return StoryCompactVerify(
        passed=verify.get("passed"),
        applicable=verify.get("applicable") is not False,
        passed_count=totals.get("passed", 0) if totals else None,
        failed_count=(totals.get("failed", 0) + totals.get("errors", 0)) if totals else None,
        skipped_count=totals.get("skipped", 0) if totals else None,
        exit_code=verify.get("exit_code"),
        output_tail="\n".join(output.splitlines()[-30:]),
        reused=bool(verify.get("reused")),
        ran_at=verify.get("ran_at"),
        base=verify.get("base"),
    )


def _queued_wait_reason(db: Session, story: Story) -> str | None:
    """Why a queued story waits (review freeze or unmet refs); None otherwise."""
    if story.status != StoryStatus.QUEUED:
        return None
    return review_freeze.freeze_reason(db, story) or story_refs.ref_wait_reason(db, story)


def _compact_story(request: Request, story_id: str) -> StoryCompactOut:
    """The gate view: same diff source as the full view (diffstat only) and
    just the last 10 events."""
    engine = request.app.state.engine
    with session_scope(engine) as db:
        story = _get_story(db, story_id)
        payload = story_payload(story, _project_executor(db, story))
        project = db.get(Project, story.project_id) if story.project_id else None
        project_name = project.name if project is not None else None
        events = list(
            reversed(
                db.exec(
                    select(StoryEvent)
                    .where(StoryEvent.story_id == story_id)
                    .order_by(StoryEvent.id.desc())  # type: ignore[union-attr]
                    .limit(10)
                ).all()
            )
        )
        compact_events = [
            StoryCompactEvent(
                kind=e.kind,
                created_at=e.created_at,
                summary=" ".join((e.data or "").split())[:160],
            )
            for e in events
        ]
        evidence: dict | None = None
        if story.evidence:
            try:
                evidence = EvidenceOut.model_validate(
                    json.loads(story.evidence)
                ).model_dump()
            except (ValueError, TypeError):
                evidence = None
        base_ref = story.base_ref
        freeze_reason = _queued_wait_reason(db, story)
        tasks = _tasks_of(db, story_id)
        lines = gate_coordinator_lines(db, story)
        thrown = _discards_of(db, story_id)
        decided = gate_decisions.decisions(
            db.exec(
                select(StoryEvent)
                .where(
                    StoryEvent.story_id == story_id,
                    StoryEvent.kind.in_(gate_decisions.SOURCE_KINDS),
                )
                .order_by(StoryEvent.id)
            ).all()
        )
    code_diff: str | None = None
    project_root = story_project_root(engine, payload["project_id"])
    if base_ref and project_root:
        try:
            code_diff = (
                workspaces.diff(project_root, story_id, base_ref, max_chars=None)
                or None
            )
        except workspaces.WorkspaceError:
            code_diff = None
    if code_diff is None and evidence is not None:
        code_diff = evidence.get("code_diff") or None
    verify = payload["verify_result"] or (evidence or {}).get("verify")
    review = payload["ai_review"]
    description = payload["description"] or ""
    spec = payload["spec"]
    return StoryCompactOut(
        id=payload["id"],
        title=payload["title"],
        project_id=payload["project_id"],
        project=project_name,
        status=payload["status"],
        stage=payload["slot_state"],
        priority=payload["priority"],
        kind=payload["kind"],
        depends_on=payload["depends_on"],
        error=payload["error"],
        fail_kind=payload["fail_kind"],
        freeze_reason=freeze_reason,
        pr_url=payload["pr_url"],
        merged=payload["merged"],
        merged_sha=payload["merged_sha"],
        merged_branch=payload["merged_branch"],
        approved_sha=payload["approved_sha"],
        no_code_reason=payload["no_code_reason"],
        discard_reason=payload["discard_reason"],
        merged_state=payload["merged_state"],
        verify=_compact_verify(verify),
        ai_verdict=payload["ai_verdict"],
        ai_review=review[:1500] if review is not None else None,
        ai_review_truncated=review is not None and len(review) > 1500,
        coder_note=payload["coder_note"],
        discards=thrown,
        decisions=decided,
        diffstat=[
            StoryCompactDiffstat(path=path, added=added, removed=removed)
            for path, added, removed in workspaces.diff_file_stats(code_diff or "")
        ],
        events=compact_events,
        tasks=tasks,
        description=description[:4000],
        description_truncated=len(description) > 4000,
        spec=spec[:4000] if spec is not None else None,
        spec_truncated=spec is not None and len(spec) > 4000,
        coordinator_lines=lines,
    )


def _discards_of(db: Session, story_id: str) -> list[DiscardOut]:
    # every field but the diff, which only the diff route reads
    columns = [getattr(DiscardRecord, name) for name in DiscardOut.model_fields]
    rows = db.exec(
        select(*columns)
        .where(DiscardRecord.story_id == story_id)
        .order_by(DiscardRecord.id)
    ).all()
    return [DiscardOut.model_validate(r, from_attributes=True) for r in rows]


# neither looks the story up: the records outlive it
@router.get("/{story_id}/discards", response_model=list[DiscardOut])
def list_discards(story_id: str, request: Request) -> list[DiscardOut]:
    with Session(request.app.state.engine) as db:
        return _discards_of(db, story_id)


@router.get("/{story_id}/discards/{record_id}/diff")
def get_discard_diff(story_id: str, record_id: int, request: Request) -> Response:
    with Session(request.app.state.engine) as db:
        row = db.get(DiscardRecord, record_id)
        if row is None or row.story_id != story_id:
            raise HTTPException(status_code=404, detail="discard record not found")
        return Response(content=row.diff, media_type="text/plain; charset=utf-8")


@router.get("/{story_id}", response_model=StoryDetailOut)
def get_story(
    story_id: str,
    request: Request,
    view: Literal["full", "compact"] = "full",
) -> StoryDetailOut | Response:
    if view == "compact":
        # bypasses response_model: the full body stays the documented default
        return JSONResponse(_compact_story(request, story_id).model_dump(mode="json"))
    # read-only, so no commit: the rows stay loaded after the close and the
    # session holds its connection for the queries only, not the
    # serialization of every event and note (12 Nov incident)
    with Session(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        events = db.exec(
            select(StoryEvent)
            .where(StoryEvent.story_id == story_id)
            .order_by(StoryEvent.id)
        ).all()
        out = StoryDetailOut(**story_payload(story, _project_executor(db, story)))
        # same branch rule as _story_out: internal stories with a pinned
        # base_ref advertise the branch carrying their executed work
        if story.base_ref:
            out.branch = f"fubala/{story.id}"
        out.target_branch = story_target_branch(db, story)
        positions, busy = _queue_annotations(db)
        _annotate(out, positions, busy)
        out.freeze_reason = _queued_wait_reason(db, story)
        if story.status == StoryStatus.EXECUTING:
            out.running_tools = _running_tools(db, [story.id]).get(story.id, [])
        notes = db.exec(
            select(StoryNote).where(StoryNote.story_id == story_id).order_by(StoryNote.id)
        ).all()
        blocking = []
        for dep_id in out.depends_on:
            dep = db.get(Story, dep_id)
            if dep is not None and dep.status != StoryStatus.DONE:
                blocking.append(
                    BlockingStory(id=dep.id, title=dep.title, status=dep.status)
                )
        out.blocking = blocking
        out.tasks = _tasks_of(db, story_id)
        out.coordinator_lines = gate_coordinator_lines(db, story)
        out.discards = _discards_of(db, story_id)
        project_id, base_ref, evidence = story.project_id, story.base_ref, story.evidence
    out.decisions = [GateDecisionOut(**d) for d in gate_decisions.decisions(events)]
    out.events = [StoryEventOut.model_validate(e, from_attributes=True) for e in events]
    out.notes = [StoryNoteOut.model_validate(n, from_attributes=True) for n in notes]
    feedback_ids: set[int] = set()
    seen_ids: set[int] = set()
    for e in events:
        if e.kind != "note":
            continue
        try:
            data = json.loads(e.data or "{}")
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        if data.get("as_feedback") and isinstance(data.get("note_id"), int):
            feedback_ids.add(data["note_id"])
        saw = data.get("coder_saw_feedback")
        if isinstance(saw, list):
            seen_ids.update(i for i in saw if isinstance(i, int))
    for n in out.notes:
        n.as_feedback = n.id in feedback_ids
        n.seen_by_coder = n.id in seen_ids
    # the settings read and the git diff run after the close: a nested
    # checkout per request deadlocked the pool (12 Nov incident)
    project_root = story_project_root(request.app.state.engine, project_id)
    if base_ref and project_root:
        try:
            out.code_diff = workspaces.diff(project_root, story_id, base_ref) or None
        except workspaces.WorkspaceError:
            out.code_diff = None
    if evidence:
        # corrupt/manual edits must not 500 the story view
        try:
            out.evidence = EvidenceOut.model_validate(json.loads(evidence))
        except (ValueError, TypeError):
            out.evidence = None
    if out.code_diff is None and out.evidence is not None:
        # no internal worktree diff to show — surface what was submitted
        # as evidence instead
        out.code_diff = out.evidence.code_diff or None
    return out


@router.get("/{story_id}/diff")
def get_story_diff(
    story_id: str,
    request: Request,
    download: bool = False,
) -> Response:
    """The UNCAPPED live worktree diff, as plain text.

    Opt-in by design: the default `code_diff` on GET /stories/{id} stays
    capped at 60k for old clients; this endpoint serves the complete diff
    (diff viewer, raw download). Read-only — it stages into a scratch index
    so it can never collide with the coder's commit in the same worktree.
    """
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        base_ref = story.base_ref
        status = story.status
        project_id = story.project_id
    project_root = story_project_root(request.app.state.engine, project_id)
    if not base_ref:
        raise HTTPException(
            status_code=404,
            detail=(
                "no diff yet — the story has no base_ref (it has not reached "
                "execution or landed no worktree)"
            ),
        )
    if status not in (
        StoryStatus.EXECUTING,
        StoryStatus.AI_REVIEW,
        StoryStatus.HUMAN_REVIEW,
        StoryStatus.DONE,
        StoryStatus.FAILED,
    ):
        raise HTTPException(
            status_code=404,
            detail=f"no diff yet — the story is still {status} (diff exists from executing onward)",
        )
    if not project_root:
        raise HTTPException(status_code=404, detail="no project root configured")
    try:
        text = workspaces.diff(project_root, story_id, base_ref, max_chars=None)
    except workspaces.WorkspaceError as e:
        raise HTTPException(
            status_code=404, detail=f"worktree missing or unreadable: {e}"
        ) from e
    if not text.strip():
        raise HTTPException(
            status_code=404,
            detail="worktree missing or empty — no changes to diff "
            "(it may have been merged or discarded)",
        )
    headers = {"Cache-Control": "no-store"}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="{story_id}.diff"'
    return Response(
        content=text,
        media_type="text/plain; charset=utf-8",
        headers=headers,
    )


@router.get("/{story_id}/headless-transcript")
def get_story_transcript(story_id: str, request: Request) -> Response:
    """The newest kept, redacted headless session transcript (read-only).

    The headless CODE executor copies the CLI's session JSONL out of the
    per-run CLAUDE_CONFIG_DIR before deleting it, redacts every line with
    the provider key as an extra literal, and records the artifact path in a
    `headless_transcript` note. This endpoint serves the newest such
    artifact; a story that never ran headless (or whose transcript could not
    be kept) is a 404.
    """
    import json as _json
    from pathlib import Path as _Path

    from ..models import StoryEvent

    with session_scope(request.app.state.engine) as db:
        _get_story(db, story_id)
        events = db.exec(
            select(StoryEvent)
            .where(StoryEvent.story_id == story_id)
            .order_by(StoryEvent.id.desc())
        ).all()
        recorded: str | None = None
        for event in events:
            try:
                data = _json.loads(event.data or "{}")
            except ValueError:
                continue
            if isinstance(data, dict) and data.get("headless_transcript"):
                path = data.get("path")
                if isinstance(path, str) and path:
                    recorded = path
                    break
    if not recorded:
        raise HTTPException(
            status_code=404,
            detail="no headless transcript for this story",
        )
    path = _Path(recorded)
    if not path.is_file():
        raise HTTPException(
            status_code=404,
            detail="the kept transcript is gone (artifact dir rotated)",
        )
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        raise HTTPException(
            status_code=404, detail=f"transcript unreadable: {e}"
        ) from e
    return Response(
        content=text,
        media_type="text/plain; charset=utf-8",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="{story_id}-transcript.jsonl"',
        },
    )


def _set_waiting(
    db: Session, story: Story, payload: StoryUpdate, request: Request
) -> StoryOut:
    """Waiting-only PATCH: settable in any status, never changes the status."""
    if payload.model_fields_set - {"waiting_on", "waiting_question"}:
        raise HTTPException(
            status_code=400, detail="waiting fields must be set in their own PATCH"
        )
    on = (payload.waiting_on or "").strip()
    if not on:
        if payload.waiting_question is not None and payload.waiting_question.strip():
            raise HTTPException(status_code=400, detail="waiting_question needs waiting_on")
        story.waiting_on = None
        story.waiting_question = None
        story.waiting_since = None
        return _commit_and_publish(
            db, story, "note", {"waiting": "cleared", "by": "operator"}
        )
    valid = {"owner", load_settings(request.app.state.engine)["owner_name"]}
    for coordinator in db.exec(select(Project.coordinator)).all():
        if coordinator and coordinator.strip():
            valid.add(coordinator.strip())
    if on not in valid:
        raise HTTPException(
            status_code=400,
            detail=f"waiting_on must be one of {sorted(valid)}",
        )
    question = (payload.waiting_question or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="waiting_question is required")
    if "\n" in question or "\r" in question:
        raise HTTPException(
            status_code=400, detail="waiting_question must be a single line"
        )
    if len(question) > 300:
        raise HTTPException(
            status_code=400, detail="waiting_question must be at most 300 characters"
        )
    story.waiting_on = on
    story.waiting_question = question
    story.waiting_since = utcnow()
    return _commit_and_publish(
        db, story, "note", {"waiting": "set", "on": on, "question": question}
    )


def _set_ask(db: Session, story: Story, payload: StoryUpdate) -> StoryOut:
    """Ask-only PATCH: settable in any status, never changes the status."""
    if payload.model_fields_set - set(ASK_FIELDS):
        raise HTTPException(
            status_code=400, detail="ask fields must be set in their own PATCH"
        )
    applied = apply_ask_fields(story, payload)
    return _commit_and_publish(db, story, "note", {"ask": "set", **applied, "by": "operator"})


@router.post("/{story_id}/fulfil_ask", response_model=StoryOut)
def fulfil_story_ask(story_id: str, payload: AskFulfil, request: Request) -> StoryOut:
    """Mark the asker's done_when as met.

    An owner ask must be live, else 409; for other asks the status is not checked."""
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        note = one_line_or_400("note", payload.note, 300)
        if not story.asked_by:
            raise HTTPException(status_code=400, detail="story has no ask (asked_by is empty)")
        if state := unfinished_owner_ask(db, story):
            raise HTTPException(status_code=409, detail=f"ask is not live: state is {state}")
        if story.fulfilled_at is not None:
            raise HTTPException(status_code=409, detail="ask is already fulfilled")
        story.fulfilled_at = utcnow()
        story.fulfilled_note = note
        return _commit_and_publish(db, story, "note", {"ask": "fulfilled", "note": note})


@router.post("/{story_id}/drop_ask", response_model=StoryOut)
def drop_story_ask(story_id: str, payload: DropAsk, request: Request) -> StoryOut:
    """Deliberately not done: the coordinator or the owner drops the ask with a reason."""
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        reason = one_line_or_400("reason", payload.reason, 300)
        if not story.asked_by:
            raise HTTPException(status_code=400, detail="story has no ask (asked_by is empty)")
        if not may_drop_ask(db, payload.by, [story.project_id]):
            raise HTTPException(
                status_code=403,
                detail="only the project coordinator or the owner can drop an ask",
            )
        story.ask_dropped_at = utcnow()
        story.ask_dropped_reason = reason
        return _commit_and_publish(
            db, story, "note",
            {"ask": "dropped", "reason": reason, "by": payload.by, "feedback": False},
        )


@router.post("/{story_id}/live_when", response_model=StoryOut)
def set_live_when(story_id: str, payload: LiveWhenBody, request: Request) -> StoryOut:
    """Coordinator says whether a story still waits on a switch (shadow, off, live)."""
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        project = db.get(Project, story.project_id) if story.project_id else None
        coordinator = (project.coordinator if project else "") or ""
        if coordinator.strip() and payload.by.casefold() != coordinator.strip().casefold():
            raise HTTPException(
                status_code=403, detail="only the project coordinator can set live_when"
            )
        if story.live_when_state != payload.state:
            story.live_when_since = utcnow()
        story.live_when_state = payload.state
        story.live_when = payload.live_when or story.live_when
        story.live_when_by = payload.by_date or story.live_when_by
        return _commit_and_publish(
            db, story, "note",
            {
                "live_when": story.live_when,
                "state": payload.state,
                "by_date": story.live_when_by.isoformat() if story.live_when_by else None,
                "reason": payload.reason,
                "by": payload.by,
                "feedback": False,
            },
        )


# Planned-epic queue guard (D8). Every place in this file that sets
# StoryStatus.QUEUED or leads to it:
#   queue_story            guarded from BACKLOG: a user moving backlog -> queued;
#                          from FAILED it is a recovery, not guarded.
#   retry_story            guarded from BACKLOG, whatever the stage: any stage
#                          from backlog starts the pipeline without the queue;
#                          retries from FAILED/BLOCKED/QUEUED are not guarded.
#   _park_story            guarded from BACKLOG when wait_then is QUEUED:
#                          wait_queue.release_due/unpark carry the move out
#                          later, so it is refused at park time.
#   reject_story           not guarded: pipeline requeue.
#   respec_story           not guarded: pipeline restart.
#   unpark_story           not guarded: the parked story's origin is unknown and
#                          a park from backlog is already refused at park time.
#   _reopen_cascade_dependents  not guarded: restores cascade victims after a
#                          recovery.
#   create_story           cannot produce QUEUED (backlog/unrefined only).
def _refuse_planned_epic_queue(db: Session, story: Story) -> None:
    epic = db.get(Epic, story.epic_id) if story.epic_id else None
    if not planned_epic_blocks_queue(story, epic):
        return
    assert epic is not None
    raise HTTPException(
        status_code=409,
        detail=(
            f'epic {epic.id} "{epic.title}" is planned: '
            "activate the epic or mark the story urgent"
        ),
    )


_PARKABLE_FROM = {StoryStatus.FAILED, StoryStatus.BACKLOG, StoryStatus.QUEUED}


def _park_story(db: Session, story: Story, payload: StoryUpdate, request: Request) -> StoryOut:
    """Waiting PATCH: park a failed, backlog or queued story until `wait_until`."""
    if payload.model_fields_set - {"wait_until", "wait_reason", "wait_then"}:
        raise HTTPException(status_code=400, detail="wait fields must be set in their own PATCH")
    if story.status not in _PARKABLE_FROM:
        raise HTTPException(
            status_code=409, detail=f"cannot park a story that is {story.status}"
        )
    if story.status == StoryStatus.BACKLOG and (
        payload.wait_then or StoryStatus.QUEUED
    ) == StoryStatus.QUEUED:
        _refuse_planned_epic_queue(db, story)
    if payload.wait_until is None:
        raise HTTPException(status_code=422, detail="wait_until is required")
    try:
        parked = wait_queue.park(
            db,
            story,
            payload.wait_until,
            payload.wait_reason or "",
            payload.wait_then or StoryStatus.QUEUED,
            "operator",
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from None
    # park() wrote the status event; publish only after the commit
    db.commit()
    bus.publish("story", {"story": parked})
    wait_queue.block_dependents(request.app.state.engine, story.id)
    db.refresh(story)
    return _story_out(story, _project_executor(db, story))


@router.post("/{story_id}/unpark", response_model=StoryOut)
def unpark_story(story_id: str, request: Request) -> StoryOut:
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        if story.status != StoryStatus.WAITING:
            raise HTTPException(
                status_code=409, detail=f"cannot unpark a story that is {story.status}"
            )
        parked = wait_queue.unpark(db, story, "operator")
        db.commit()
        bus.publish("story", {"story": parked})
        return _story_out(story, _project_executor(db, story))


@router.patch("/{story_id}", response_model=StoryOut)
def update_story(story_id: str, payload: StoryUpdate, request: Request) -> StoryOut:
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        # Spec-gate model switch: at human_review with no executed work
        # (base_ref unset), the operator may still
        # pick the coder model — the coder run reads story.model from the DB
        # row, so setting it here lands before any execution. Everything else
        # stays locked; the code gate (base_ref set) is never editable.
        # Explicit `model: null` does NOT match (no silent fallback to skill
        # routing) and keeps the 409.
        changed = {
            field for field in payload.model_fields_set if getattr(payload, field) is not None
        }
        if payload.model_fields_set & {"waiting_on", "waiting_question"}:
            return _set_waiting(db, story, payload, request)
        if payload.model_fields_set & set(ASK_FIELDS):
            return _set_ask(db, story, payload)
        if payload.model_fields_set & {"wait_until", "wait_reason", "wait_then"}:
            return _park_story(db, story, payload, request)
        if changed == {"priority"}:
            # priority-only PATCH: any status except done, so an operator can
            # mark a story that is already past the editable states
            if story.status == StoryStatus.DONE:
                raise HTTPException(
                    status_code=409, detail="story is done; its priority cannot change"
                )
            previous_priority = story.priority
            story.priority = payload.priority
            return _commit_and_publish(
                db,
                story,
                "note",
                {
                    "priority": True,
                    "from": previous_priority,
                    "to": story.priority,
                    "by": "operator",
                },
            )
        if (
            story.status == StoryStatus.HUMAN_REVIEW
            and not story.base_ref
            and changed == {"model"}
        ):
            previous_model = story.model
            story.model = _resolve_model_or_400(request, payload.model)
            return _commit_and_publish(
                db,
                story,
                "note",
                {
                    "model_switch": True,
                    "from": previous_model,
                    "to": story.model,
                    "gate": "spec",
                    "by": "operator",
                },
            )
        if story.status not in EDITABLE_STATUSES:
            raise HTTPException(
                status_code=409,
                detail=f"story is {story.status} and cannot be edited "
                "(only backlog/queued/failed/blocked stories are editable)",
            )
        if payload.model is not None:
            story.model = _resolve_model_or_400(request, payload.model)
        if payload.priority is not None:
            story.priority = payload.priority
        if payload.change_type is not None:
            story.change_type = payload.change_type
        for field in ("title", "description", "acceptance"):
            value = getattr(payload, field)
            if value is not None:
                setattr(story, field, value)
        if payload.epic_id is not None:
            new_epic_id = payload.epic_id or None
            if story.base_ref:
                new_target = epic_targets(db).get(new_epic_id)
                if new_target != story_target_branch(db, story):
                    raise HTTPException(
                        status_code=409,
                        detail="story has started: it cannot move to an epic "
                        "with a different target_branch",
                    )
            story.epic_id = new_epic_id
        if payload.depends_on is not None:
            _validate_dependencies(db, story_id, payload.depends_on)
            story.depends_on = json.dumps(payload.depends_on)
        warnings: list[str] = []
        if payload.refs is not None:
            valid_refs = _validate_refs(db, story.project_id, payload.refs)
            story.refs = json.dumps(valid_refs)
            warnings = story_refs.size_warnings(
                db, valid_refs, load_settings(request.app.state.engine)["ref_file_cap_bytes"]
            ) + story_refs.unreadable_ref_warnings(db, valid_refs)
        if payload.execution is not None:
            if payload.execution not in StoryExecution.SETTABLE:
                raise HTTPException(
                    status_code=400,
                    detail=_execution_rejected(payload.execution),
                )
        if "execution" in payload.model_fields_set:
            # explicit key = explicit intent; null clears the override so the
            # story inherits Project.executor again, a value switches it.
            # (Omitting the key entirely stays a no-op.)
            if payload.execution is None:
                if story.execution is not None:
                    story.execution = None
            elif payload.execution != effective_execution(
                story, _project_executor(db, story)
            ):
                story.execution = payload.execution
        if payload.kind is not None:
            if payload.kind not in StoryKind.ALL:
                raise HTTPException(
                    status_code=400,
                    detail=f"kind must be one of {list(StoryKind.ALL)}",
                )
            if payload.kind != (story.kind or StoryKind.CODE):
                story.kind = payload.kind
        if "max_tool_calls" in payload.model_fields_set:
            # explicit key = explicit intent; null clears the override so the
            # story inherits the app's tools_max_calls setting again. Only
            # editable stories reach this point (409 above otherwise); the
            # spec-gate equivalent lives in approve_story's payload handling.
            story.max_tool_calls = payload.max_tool_calls
        # Gates are editable with the same guard as `execution` (only
        # backlog/queued/failed). An explicit null clears back to "human"
        # — never to the project default, which was resolved at create.
        for gate_field in ("gate_spec", "gate_code"):
            if gate_field in payload.model_fields_set:
                value = getattr(payload, gate_field)
                story.__setattr__(
                    gate_field, value if value in StoryGate.ALL else StoryGate.HUMAN
                )
        out = _commit_and_publish(db, story, "note", {"edited": True})
        out.warnings = warnings
        return out


@router.delete("/{story_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_story(
    story_id: str,
    request: Request,
    by: str | None = None,
    reason: str | None = None,
    replaced_by: str | None = None,
) -> Response:
    engine = request.app.state.engine

    def check(db: Session) -> Story:
        story = _get_story(db, story_id)
        refuse_agent_on_cycle(db, story, request)
        if request.app.state.story_runner.is_running(story_id):
            raise HTTPException(status_code=409, detail="story is currently being processed")
        _refuse_live_dependents(db, story.id)
        return story

    with Session(engine) as db:
        check(db)
    discards.record(
        engine, story_id, action="delete", request=request,
        by=by, reason=reason, replaced_by=replaced_by,
    )  # fmt: skip
    with session_scope(engine) as db:
        story = check(db)
        # read while the row exists: a merged done story needs its approved_sha
        subject = discards.load(db, story_id)
        for event in db.exec(
            select(StoryEvent).where(StoryEvent.story_id == story_id)
        ).all():
            db.delete(event)
        for note in db.exec(
            select(StoryNote).where(StoryNote.story_id == story_id)
        ).all():
            db.delete(note)
        db.flush()  # children first: no ORM relationship orders the deletes
        db.delete(story)
    # best-effort: a deleted story leaves no merged or recorded worktree
    # behind (current or legacy location)
    if subject.root:
        try:
            discards.remove(engine, story_id, subject.root, subject=subject)
        except workspaces.WorkspaceError as e:
            log.debug("discarding worktree for deleted story %s failed: %s", story_id, e)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---- lifecycle actions ------------------------------------------------


@router.post("/{story_id}/queue", response_model=StoryOut)
def queue_story(story_id: str, request: Request) -> StoryOut:
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        _refuse_task(story)
        if story.status == StoryStatus.PROPOSED:
            raise HTTPException(status_code=409, detail=PROPOSAL_DETAIL)
        if story.status == StoryStatus.UNREFINED:
            raise HTTPException(status_code=409, detail=UNREFINED_DETAIL)
        if story.status not in {StoryStatus.BACKLOG, StoryStatus.FAILED}:
            raise HTTPException(
                status_code=409,
                detail=f"cannot queue a story that is {story.status}",
            )
        if story.status == StoryStatus.BACKLOG:
            _refuse_planned_epic_queue(db, story)
        prev = story.status
        story.status = StoryStatus.QUEUED
        story.queued_at = utcnow()
        out = _commit_and_publish(db, story, "status", {"from": prev, "to": story.status})
        # a failed story re-queued by an operator is the same recovery as a
        # retry: cascade dependents that only failed because of it come back
        _reopen_cascade_dependents(db, story)
        return out


@router.post("/{story_id}/unqueue", response_model=StoryOut)
def unqueue_story(
    story_id: str, request: Request, payload: UnqueueBody | None = None
) -> StoryOut:
    """Queued -> backlog. A story parked at the spec gate (human_review, never
    executed: no base_ref) also goes back to backlog, with a required reason
    stored as a note. Queue re-specs it; retry stage=human_review returns it
    to the gate with the spec kept."""
    from ..guardrails import redact_secrets

    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        refuse_agent_on_cycle(db, story, request)
        spec_gate = story.status == StoryStatus.HUMAN_REVIEW and not story.base_ref
        if story.status not in (StoryStatus.QUEUED, StoryStatus.BLOCKED) and not spec_gate:
            raise HTTPException(
                status_code=409, detail=f"cannot unqueue a story that is {story.status}"
            )
        prev = story.status
        if not spec_gate:
            story.status = StoryStatus.BACKLOG
            if prev == StoryStatus.BLOCKED:
                story.error = None  # the "dependency failed" text is stale
            return _commit_and_publish(
                db, story, "status", with_actor_role({"from": prev, "to": story.status}, request)
            )
        by = payload.by if payload else "local"
        reason = redact_secrets((payload.reason if payload else None) or "").strip()
        if not reason:
            raise HTTPException(
                status_code=400,
                detail="a reason is required to unqueue a story at the spec gate",
            )
        db.add(StoryNote(story_id=story.id, body=f"Parked at spec gate: {reason}", author=by))
        story.status = StoryStatus.BACKLOG
        return _commit_and_publish(
            db,
            story,
            "status",
            with_actor_role(
                {"from": prev, "to": story.status, "gate": "spec", "reason": reason, "by": by},
                request,
            ),
        )


@router.post("/{story_id}/approve", response_model=StoryOut)
def approve_story(
    story_id: str,
    payload: ApproveBody,
    request: Request,
    background_tasks: BackgroundTasks,
) -> StoryOut:
    """The human gate, with two faces: approving a spec sends the story to
    execution (a coder agent in a worktree); approving reviewed code merges
    the worktree branch and finishes the story.

    A story parked with "failed with unmerged work: ..." answers 409: retry it
    first (retry_story).

    Story kind decides which face applies:
    code → the full worktree pipeline; info/prep → no worktree is ever
    touched, approval finishes the story (prep only once ≥1 child story
    links back via depends_on). Code stories at the spec gate need write
    tools enabled (409 otherwise)."""
    # the fetch of an approve without a worktree runs with no session open, and
    # before the writes below: closing the session later would commit or lose them
    ctx = snapshot = root = fetched = None
    with session_scope(request.app.state.engine) as db:
        story = db.get(Story, story_id)
        if (
            story is not None
            and (story.kind or StoryKind.CODE) == StoryKind.CODE
            and story.status == StoryStatus.HUMAN_REVIEW
            and story.base_ref
            and not finish.is_parked(story)
            and story.pr_index is not None
        ):
            project = db.get(Project, story.project_id) if story.project_id else None
            if (
                project is not None
                and project.delivery == ProjectDelivery.PUSH
                and not workspaces.worktree_exists(project.root, story_id)
            ):
                root = project.root
                snapshot = _head_snapshot(story)
                try:
                    ctx = finish.head_context(db, story)
                except (workspaces.RemoteError, forge_errors.PullRequestError) as e:
                    fetched = e
    if ctx is not None:
        try:
            fetched = finish.fetch_head(ctx)
        except (workspaces.RemoteError, forge_errors.PullRequestError) as e:
            # raised at the landing, so the other gates still answer first
            fetched = e
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        _refuse_task(story)
        if story.status == StoryStatus.PROPOSED:
            raise HTTPException(status_code=409, detail=PROPOSAL_DETAIL)
        if story.status == StoryStatus.UNREFINED:
            raise HTTPException(status_code=409, detail=UNREFINED_DETAIL)
        if story.status != StoryStatus.HUMAN_REVIEW:
            raise HTTPException(
                status_code=409,
                detail=f"only stories in human review can be approved (story is {story.status})",
            )
        # checked here: `_close_if_pr_merged` may restore a worktree later
        if snapshot is not None and (
            _head_snapshot(story) != snapshot
            or workspaces.worktree_exists(root, story_id)
        ):
            raise HTTPException(
                status_code=409,
                detail="cannot approve: the story changed during the fetch; approve again",
            )
        if finish.is_parked(story):
            # the code may be unverified and unreviewed
            raise HTTPException(status_code=409, detail=PARKED_DETAIL)
        if story.execution is not None and story.execution not in StoryExecution.SETTABLE:
            # a stored external row must never reach the coder pipeline
            raise HTTPException(
                status_code=409,
                detail="story has a legacy execution value; supersede it",
            )
        if not story.spec:
            raise HTTPException(status_code=409, detail="story has no spec to approve")
        if story.base_ref and story.scope_verdict in SCOPE_VERDICTS_HUMAN_ONLY:
            # the diff left the scope: the code-gate approve is human-only
            require_human(
                "approve story",
                f"scope verdict {story.scope_verdict}: ask the owner or file a proposal",
            )(request)
        if payload.model is not None:
            # Spec-gate model switch on approve: pick the coder model in the
            # same transaction as the status flip (the coder reads story.model
            # from the DB row, so this is race-free). The code gate
            # (base_ref set) stays locked.
            # Applied BEFORE any branch below so every approval path sees it.
            if story.base_ref:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "model can only be switched at the spec gate "
                        "(human review with no executed work)"
                    ),
                )
            previous_model = story.model
            story.model = _resolve_model_or_400(request, payload.model)
            record_event(
                db,
                story.id,
                "note",
                {
                    "model_switch": True,
                    "from": previous_model,
                    "to": story.model,
                    "gate": "spec",
                    "by": payload.by,
                },
            )
        # Spec-gate budget, same gate rules as the model switch: the coder
        # reads story.max_tool_calls from the DB row at execute time, so
        # setting it in the same transaction is race-free. The code gate
        # (base_ref set) stays locked; without an explicit value the spec
        # writer's proposal fills an empty budget.
        if story.base_ref:
            if payload.max_tool_calls is not None:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "max_tool_calls can only be set at the spec gate "
                        "(human review with no executed work)"
                    ),
                )
        else:
            _apply_spec_budget(db, story, payload.max_tool_calls, payload.by)
        prev = story.status
        story.approved_by = payload.by

        if (story.kind or StoryKind.CODE) != StoryKind.CODE:
            # info/prep: the spec pipeline already delivered the artifact
            # (the document / the child stories); there is no code to
            # execute and no worktree to merge. This branch must stay ABOVE
            # the base_ref/worktree path (a non-code story should never have
            # one, but never route it into a merge if it somehow does).
            kind = story.kind or StoryKind.CODE
            story.spec_rejects = 0  # a human approved the spec: reject loop over
            record_event(db, story.id, "spec_approved", {"by": payload.by})
            children: list[str] = []
            if kind == StoryKind.PREP:
                children = unblock.dependent_ids(db, {story_id})
                if not children:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "prep story has no linked children — create at least "
                            "one story with depends_on=["
                            f"{story_id}] (and this story's epic_id) first"
                        ),
                    )
            finish.set_final(db, story, StoryStatus.DONE)
            gate_decisions.record(
                db, story.id, "approve", "spec", payload.by, actor_fields(request)
            )
            return _commit_and_publish(
                db,
                story,
                "status",
                {
                    "from": prev,
                    "to": story.status,
                    "approved_by": payload.by,
                    "kind": kind,
                    "children": len(children) if kind == StoryKind.PREP else 0,
                },
            )

        if story.base_ref:
            if payload.consumer_story_id is not None:
                if db.get(Story, payload.consumer_story_id) is None:
                    raise HTTPException(
                        status_code=422,
                        detail=f"consumer story {payload.consumer_story_id} not found",
                    )
                story.consumer_story_id = payload.consumer_story_id
            if (payload.no_consumer_reason or "").strip():
                story.no_consumer_reason = payload.no_consumer_reason.strip()
            if payload.consumer_story_id is not None or story.no_consumer_reason:
                record_event(
                    db,
                    story.id,
                    "note",
                    {
                        "consumer_link": payload.consumer_story_id,
                        "no_consumer_reason": story.no_consumer_reason,
                        "by": payload.by,
                    },
                )
            return _land_executed_story(
                request.app.state.engine,
                background_tasks,
                db,
                story,
                prev,
                payload.by,
                payload.override_verify,
                payload.justification,
                actor=actor_fields(request),
                fetched=fetched,
            )

        from ..guardrails import ToolPolicy

        policy = ToolPolicy.from_settings(load_settings(request.app.state.engine))
        if not policy.write_tools_enabled:
            # session_scope rolls back: the story stays in human_review
            raise HTTPException(
                status_code=409,
                detail=(
                    "write tools are disabled in Settings; enable "
                    "write_tools_enabled to execute code stories"
                ),
            )
        story.spec_rejects = 0  # a human approved the spec: reject loop over
        record_event(db, story.id, "spec_approved", {"by": payload.by})
        story.status = StoryStatus.EXECUTING
        gate_decisions.record(
            db, story.id, "approve", "spec", payload.by, actor_fields(request)
        )
        return _commit_and_publish(
            db,
            story,
            "status",
            {"from": prev, "to": story.status, "approved_by": payload.by, "execute": True},
        )


def _head_snapshot(story: Story) -> tuple:
    """What must not change while the approved head is fetched."""
    return (
        story.base_ref,
        story.pushed_sha,
        story.approved_sha,
        story.code_reject_head,
        story.pr_index,
    )


def _land_executed_story(
    engine,
    background_tasks,
    db: Session,
    story: Story,
    prev: str,
    approved_by: str | None,
    override_verify: bool = False,
    justification: str | None = None,
    *,
    conflict_round: bool = False,
    actor: dict[str, str] | None = None,
    fetched: str | Exception | None = None,
) -> StoryOut:
    """The code gate's landing branch, shared by the HTTP endpoint and the
    auto gate (which passes approved_by="auto (gate)" and never an override).

    Order of checks: 409 when the spec provides something and the story has
    neither a consumer_story_id nor a no_consumer_reason; 409 "landing
    paused" when the project has landing_paused and delivery is not PUSH
    (merge delivery only); the red-verify guard (409, or 422 when
    override_verify has no justification). Then merge (with the self-update
    hook) or push+PR delivery.

    With an `actor` the approval is recorded as a gate decision, after those
    checks and before merge or push; a conflict round passes none."""
    story_id = story.id
    provides = provides_of(story.spec)
    if provides and not (story.consumer_story_id or (story.no_consumer_reason or "").strip()):
        raise HTTPException(
            status_code=409,
            detail=(
                f"provides <{', '.join(provides)}>: consumer story? "
                "pass consumer_story_id or no_consumer_reason"
            ),
        )
    settings = load_settings(engine)
    gate_project = db.get(Project, story.project_id) if story.project_id else None
    if (
        gate_project is not None
        and gate_project.landing_paused
        and (gate_project.delivery or ProjectDelivery.MERGE) != ProjectDelivery.PUSH
    ):
        raise HTTPException(
            status_code=409,
            detail=f"landing paused: {gate_project.landing_pause_reason}",
        )
    # merge gate: verification is configured and failed -> the human
    # must reject (feedback) or discard instead of merging red code.
    # The one exception is an explicit operator override with a
    # justification — that path stamps the override into verify_result
    # and the event log so it is auditable forever.
    overridden = False
    if story.verify_result:
        verify = json.loads(story.verify_result)
        # {"applicable": false} (info/prep) has no `passed` — it must
        # never read as a failure. Unreachable for non-code today (the
        # kind branch above finishes those stories with no base_ref),
        # but a story edited from code to info mid-flight could land
        # here with a stamped n/a, so guard anyway.
        if verify.get("applicable") is not False and not verify.get("passed", True):
            if not override_verify:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "verification failed after "
                        f"{verify.get('attempts')} attempt(s) — reject the story with "
                        "feedback, discard the changes, or approve with "
                        "override_verify + justification"
                    ),
                )
            justification = (justification or "").strip()
            if not justification:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "override_verify requires a justification — describe "
                        "why the failed verification is acceptable to merge"
                    ),
                )
            overridden = True
            prior_output = str(verify.get("output") or "")
            tail = prior_output[-2000:]
            story.verify_result = json.dumps(
                {
                    "passed": True,
                    "command": "operator override",
                    "attempts": verify.get("attempts"),
                    "output": (justification + "\n\n--- prior failed output ---\n" + tail),
                }
            )
            record_event(
                db,
                story_id,
                "verify",
                {
                    "passed": True,
                    "override": True,
                    "by": approved_by,
                    "justification": justification[:2000],
                    **(actor or {}),
                },
            )
            record_event(
                db,
                story_id,
                "note",
                {
                    "feedback": False,
                    "reason": f"verify override approved: {justification}",
                    "by": approved_by,
                },
            )
            db.add(story)
    if actor is not None:
        gate_decisions.record(
            db,
            story_id,
            "approve",
            "code",
            approved_by,
            actor,
            reason=justification[:2000] if overridden else None,
            override_verify=overridden,
            review_skipped=gate_decisions.review_skipped(db, story_id),
        )
    # The merge/discard root comes from the STORY'S project (the
    # worktree was created there by the runner), with the global
    # project_root setting as fallback — they only coincide in
    # single-project setups. Root resolution is shared with the
    # detail/diff endpoints via story_project_root.
    push_project = (
        db.get(Project, story.project_id) if story.project_id else None
    )
    project_root = story_project_root(engine, story.project_id)
    # Delivery mode: a project configured for "push" ships the branch
    # to the remote instead of merging into the root checkout.
    if push_project is not None and (
        push_project.delivery or ProjectDelivery.MERGE
    ) == ProjectDelivery.PUSH:
        return _approve_push(
            db,
            story,
            prev,
            push_project,
            approved_by,
            conflict_round=conflict_round,
            fetched=fetched,
        )
    # resolved before discard, which may clear the story's git config
    target = story_target_branch(db, story)

    def check(head: str) -> None:
        finish.check_approval(db, story, head)
        finish.record_approval(db, story, head, approved_by, conflict_round=conflict_round)
        if not conflict_round:
            _note_approved_files(db, story, project_root, head)

    try:
        if blocker := workspaces.merge_blocker(project_root, story_id):
            raise HTTPException(status_code=409, detail=f"merge failed: {blocker}")
        workspaces.merge(project_root, story_id, target=target, check=check)
    except workspaces.NoOwnWorkError:
        _refuse_no_work(db, story, prev, approved_by)
    except (workspaces.RemoteError, forge_errors.PullRequestError) as e:
        _remote_down(db, story, prev, approved_by, str(e))
    except workspaces.WorkspaceError as e:
        raise HTTPException(status_code=409, detail=f"merge failed: {e}") from e
    proof = finish.prove_sha(db, story)
    if proof.ok is None:
        _remote_down(db, story, prev, approved_by, "cannot read the remote target")
    if not finish.set_final(db, story, StoryStatus.DONE, proof=proof):
        error = (
            f"land failed: merged locally, not on origin/{proof.branch}; "
            f"push {proof.branch}, then approve again"
            if proof.why == "unmerged"
            else proof.error
        )
        return _park_gate(db, story, prev, approved_by, error)
    story.error = None
    # the code is merged and the story finished: the reject marker
    # belongs to a round that is over (hygiene, same as discard)
    story.code_reject_head = None
    out = _commit_and_publish(
        db,
        story,
        "status",
        {"from": prev, "to": story.status, "approved_by": approved_by, "merged": True},
    )
    workspaces.discard(project_root, story_id)
    # Self-update manages the FUBALA checkout only: the helper
    # restarts this server onto the merge it just made and reverts it
    # if the new code won't boot. A story merged into a foreign
    # project repo must not restart Fubala — gate on the merge root
    # being the global root (the only branch that fired before).
    if not target and settings.get("self_update_enabled") and Path(project_root).resolve() == Path(
        settings.get("project_root") or ""
    ).resolve():
        # restart onto the new code; the detached helper waits for this
        # server to exit (background task, post-response) and reverts
        # the merge if the new code won't boot
        from ..config import get_settings

        _spawn_self_update(
            {
                "port": get_settings().port,
                "host": get_settings().host,
                "old_pid": os.getpid(),
                "repo": str(Path(project_root).resolve()),
                "db": engine.url.database,
                "story": story_id,
                "merge_sha": workspaces.head(project_root),
                # stories.py lives in backend/app/routers/ — the
                # package root is three levels up
                "backend_dir": str(Path(__file__).resolve().parent.parent.parent),
            },
            background_tasks,
        )
    return out


def _park_gate(
    db: Session, story: Story, prev: str, approved_by: str | None, error: str
) -> StoryOut:
    """Stay at (or return to) the human gate with a land error; commits."""
    story.status = StoryStatus.HUMAN_REVIEW
    story.error = error
    story.land_state = None
    record_event(db, story.id, "note", {"error": error, "by": "fubala"})
    return _commit_and_publish(
        db,
        story,
        "status",
        {"from": prev, "to": story.status, "approved_by": approved_by, "error": error},
    )


def _refuse_no_work(db: Session, story: Story, prev: str, approved_by: str | None):
    _park_gate(db, story, prev, approved_by, finish.NO_CHANGES)
    raise HTTPException(status_code=409, detail=finish.NO_CHANGES)


def _remote_down(
    db: Session, story: Story, prev: str, approved_by: str | None, message: str
):
    """The remote or the forge failed: never `failed`, approve again retries."""
    _park_gate(db, story, prev, approved_by, f"land failed: push failed: {message}")
    raise HTTPException(status_code=409, detail=f"push failed: {message}")


def _refuse_unproven_merge(db: Session, story: Story, proof: finish.Proof):
    """A merged PR without a proof on an operator action: the poller's
    outcomes, answered with 409."""
    if proof.ok is None:
        raise HTTPException(
            status_code=409, detail="cannot verify the merge: the remote cannot be read"
        )
    if proof.why != "missing":
        finish.set_final(db, story, StoryStatus.DONE, proof=proof)  # merged=False
        _park_landing(db, story, proof.error)
    elif story.status == StoryStatus.LANDING:
        _settle_unproven(db, story, proof)
    raise HTTPException(status_code=409, detail=proof.error)


def _note_approved_files(db: Session, story: Story, project_root: str, sha: str) -> None:
    """What the approval put on the branch: the landed-diff check reads it."""
    if not (sha and story.base_ref and project_root):
        return
    try:
        files = workspaces.changed_files(project_root, story.base_ref, sha).split()
    except workspaces.WorkspaceError:
        return
    record_event(db, story.id, "note", {"approved_files": files, "pushed_sha": sha})


def _approve_fetched_branch(
    db: Session,
    story: Story,
    prev: str,
    approved_by: str | None,
    fetched: str | Exception | None = None,
) -> None:
    """Approve again without a worktree: the fetched tip of the story branch.

    `fetched` is the tip, or the fetch error, of a fetch the caller already
    ran; without it the fetch runs here."""
    try:
        if isinstance(fetched, Exception):
            raise fetched
        head = finish.fetched_head(db, story) if fetched is None else fetched
        finish.check_approval(db, story, head)
    except workspaces.NoOwnWorkError:
        _refuse_no_work(db, story, prev, approved_by)
    except (workspaces.RemoteError, forge_errors.PullRequestError) as e:
        _remote_down(db, story, prev, approved_by, str(e))
    finish.record_approval(db, story, head, approved_by)


def _close_if_pr_merged(
    db: Session, story: Story, project: Project, by: str | None
) -> StoryOut | None:
    """The story's PR already merged: finish it as done when the merge is
    proven and nothing is left over.

    None when there is no PR to read, it is not merged, or the forge cannot
    be asked (an outage must not block landing; the foreign-commit guard in
    `workspaces.push` still protects the branch). None also when the merge
    lacks work: the worktree is then restored so the branch is delivered
    again as a new PR."""
    from ..forge import forge_for

    if story.pr_index is None or not all(
        (project.pr_api_base, project.pr_repo, project.pr_base_branch, project.pr_token_file)
    ):
        return None
    try:
        info = forge_for(project).get_pull(
            base_url=project.pr_api_base,
            repo=project.pr_repo,
            token=forge_errors.read_token(project.pr_token_file),
            index=story.pr_index,
        )
    except forge_errors.PullRequestError:
        return None
    if not info.get("merged"):
        return None
    try:
        dirty = workspaces.worktree_dirty(project.root, story.id)
    except workspaces.WorkspaceError:
        dirty = False
    if dirty:
        return None
    prev = story.status
    proof = finish.prove_pr(
        db, story, info.get("merge_commit_sha"), info.get("head_sha")
    )
    if proof.ok is None:
        _remote_down(db, story, prev, by, "cannot read the remote target")
    if proof.ok is False and proof.why == "missing":
        # not visible yet: the poller dwells on it
        story.status = StoryStatus.LANDING
        story.error = None
        story.land_state = None
        return _commit_and_publish(
            db,
            story,
            "status",
            {"from": prev, "to": story.status, "approved_by": by, "landing": True},
        )
    if proof.ok is False:
        try:
            workspaces.restore_worktree(project.root, story.id)
        except workspaces.WorkspaceError:
            _park_gate(db, story, prev, by, proof.error)
            raise HTTPException(status_code=409, detail=proof.error) from None
        return None
    record_event(
        db,
        story.id,
        "note",
        {"delivery": "push", "already_merged": True, "pr_index": story.pr_index, "by": by},
    )
    _finish_merged_pull(db, project, story, info)
    db.refresh(story)
    return _story_out(story, _project_executor(db, story), story_target_branch(db, story))


def _approve_push(
    db: Session,
    story: Story,
    prev: str,
    project: Project,
    approved_by: str | None,
    *,
    conflict_round: bool = False,
    fetched: str | Exception | None = None,
) -> StoryOut:
    """Push-mode approval: push `fubala/<story>` to the remote (plus an
    optional Gitea pull request) instead of merging into the root checkout.

    Failure policy: an unreachable remote or forge parks the story in
    human_review for a retry; a local refusal marks it FAILED only when it
    holds no unmerged work, otherwise it parks. A note
    records what was attempted, the worktree is KEPT (the only evidence of the
    work), and the operator gets a 409 naming the error.

    A PR whose head is already red starts a new landing run through
    `_update_branch_and_reland` instead of a plain re-enter."""
    story_id = story.id

    closed = _close_if_pr_merged(db, story, project, approved_by)
    if closed is not None:
        return closed

    # Idempotent re-land: a story the poller bounced back to this gate
    # (merge conflict / failed CI / closed PR) still has its PR open and its
    # branch on the remote — the worktree was discarded when landing began,
    # so `workspaces.push` below would die on "branch does not exist" and
    # the operator could never re-arm the watch by approving again. There is
    # nothing local to deliver a second time: just re-enter landing and let
    # the poller read the PR (retry-land is the other way in, for when the
    # base itself needs updating on Gitea's side).
    if story.pr_index is not None and not workspaces.worktree_exists(
        project.root, story_id
    ):
        _approve_fetched_branch(db, story, prev, approved_by, fetched)
        if (story.error or "").startswith("land failed: main moved during land"):
            # main moved under a green suite: a bare re-enter would read the
            # same red head again, so update the branch first (the helper
            # also resets the re-land attempt count)
            return _update_branch_and_reland(
                db, story, project, approved_by, approve=True
            )
        if all((project.pr_api_base, project.pr_repo, project.pr_token_file)):
            from ..forge import forge_for

            red = False
            try:
                token = forge_errors.read_token(project.pr_token_file)
                info = forge_for(project).get_pull(
                    project.pr_api_base, project.pr_repo, token, int(story.pr_index)
                )
                head = info.get("head_sha") or story.pushed_sha
                if info.get("state") == "open" and head:
                    red = forge_for(project).combined_status(
                        project.pr_api_base, project.pr_repo, token, str(head)
                    ) == "failure"
            except forge_errors.PullRequestError as e:
                _remote_down(db, story, prev, approved_by, str(e))
            if red:
                # a bare re-enter would read the old red result again
                return _update_branch_and_reland(
                    db, story, project, approved_by, approve=True
                )
        record_event(
            db,
            story_id,
            "note",
            {
                "delivery": "push",
                "re_land": True,
                "pr_index": story.pr_index,
                "pr_url": story.pr_url,
                "approved_by": approved_by,
            },
        )
        story.status = StoryStatus.LANDING
        story.error = None
        story.land_state = None
        return _commit_and_publish(
            db,
            story,
            "status",
            {
                "from": prev,
                "to": story.status,
                "approved_by": approved_by,
                "landing": True,
                "re_land": True,
                "pr_index": story.pr_index,
                "pr_url": story.pr_url,
            },
        )

    return _deliver_push(
        db, story, prev, project, approved_by, conflict_round=conflict_round, merged_checked=True
    )


# Story ids whose push-delivery approve runs in this process right now; the
# land poller must not resume them.
_APPROVES_IN_FLIGHT: set[str] = set()

_APPROVING_RE = re.compile(
    r"^approving:(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)"
    r":(\d+):(.*)$"
)


def _approving_stamp(land_state: str | None) -> tuple[datetime, int, str | None] | None:
    """Parse `approving:<iso>:<attempt>:<by>`; None when it does not parse."""
    m = _APPROVING_RE.match(land_state or "")
    if m is None:
        return None
    try:
        ts = datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts, int(m.group(2)), (m.group(3) or None)


def _deliver_push(
    db: Session,
    story: Story,
    prev: str,
    project: Project,
    approved_by: str | None,
    attempt: int = 1,
    *,
    conflict_round: bool = False,
    merged_checked: bool = False,
) -> StoryOut:
    """Push + PR part of a push-delivery approve, shared by the endpoint and
    the land poller. Stamps `land_state` before pushing so a cut-off approve
    can be resumed; every handled exit clears the stamp, a BaseException
    leaves it (like a crash)."""
    story_id = story.id
    if story_id in _APPROVES_IN_FLIGHT:
        raise HTTPException(status_code=409, detail="approve already in flight")
    _APPROVES_IN_FLIGHT.add(story_id)
    try:
        if not merged_checked:
            closed = _close_if_pr_merged(db, story, project, approved_by)
            if closed is not None:
                return closed
        story.land_state = (
            f"approving:{as_utc_iso(utcnow())}:{attempt}:{approved_by or ''}"
        )
        db.add(story)
        db.commit()
        return _deliver_push_inner(
            db, story, prev, project, approved_by, conflict_round=conflict_round
        )
    finally:
        _APPROVES_IN_FLIGHT.discard(story_id)


def _deliver_push_inner(
    db: Session,
    story: Story,
    prev: str,
    project: Project,
    approved_by: str | None,
    *,
    conflict_round: bool = False,
) -> StoryOut:
    from ..forge import forge_for

    story_id = story.id
    branch = f"fubala/{story_id}"
    pushed_sha = ""
    pr_url: str | None = None
    pr_index: int | None = None
    reused_pr = False
    resolved_409 = False
    merge_train_on = False
    try:
        # base_ref = the story's pinned fork point: workspaces.push refuses
        # an empty push against it, so an approve can never land nothing.
        primary = db.get(Repo, project.primary_repo_id) if project.primary_repo_id else None
        try:
            verify_tree = (json.loads(story.verify_result or "null") or {}).get("tree")
        except (ValueError, AttributeError):
            verify_tree = None
        push_env: dict[str, str] | None = None
        if project.pr_token_file:
            push_env = forge_for(project).push_env(
                project.pr_api_base or "", forge_errors.read_token(project.pr_token_file)
            )
        push_kwargs = {"extra_env": push_env} if push_env else {}
        pushed = workspaces.push(
            project.root,
            story_id,
            base_ref=story.base_ref,
            repo=primary,
            verify_tree=verify_tree,
            expected_remote=story.pushed_sha,
            check=lambda head: finish.check_approval(db, story, head),
            **push_kwargs,
        )
        pushed_sha = str(pushed) if pushed else ""
        if pushed_sha:
            # stored before anything lands: the proof starts here
            story.pushed_sha = pushed_sha
            finish.record_approval(
                db, story, pushed_sha, approved_by, conflict_round=conflict_round
            )
            if not conflict_round:
                _note_approved_files(db, story, project.root, pushed_sha)
        if getattr(pushed, "adopted", False):
            # the worktree HEAD was not on fubala/<id> (a coder that
            # committed on another branch): the story branch was moved onto
            # that HEAD before the push — the reviewed work is what lands
            record_event(
                db,
                story_id,
                "note",
                {
                    "delivery": "push",
                    "adopted_worktree_head": True,
                    "from_branch": getattr(pushed, "head_branch", "") or "(detached)",
                    "pushed_sha": pushed_sha,
                    "feedback": False,
                    "reason": (
                        "story branch adopted the worktree HEAD "
                        f"({getattr(pushed, 'head_branch', '') or 'detached'}) "
                        "before the push"
                    ),
                },
            )
        # All four pr_* fields set => also open a pull request. Anything
        # missing means "push only" (deliberately partial, not an error).
        if all(
            (
                project.pr_api_base,
                project.pr_repo,
                project.pr_base_branch,
                project.pr_token_file,
            )
        ):
            # Merge train: the batch PR is opened later, by the flush. The
            # story only joins the project's forming batch here (its branch
            # is on the remote); the worktree is KEPT so a bounced member's
            # work survives for the coder.
            from .. import train as train_module

            if train_module.train_enabled(project):
                if not train_module.train_ready(project):
                    raise workspaces.WorkspaceError(
                        "merge train requires push delivery and the full pr_* "
                        "wiring on the project"
                    )
                merge_train_on = True
            if not merge_train_on:
                token = forge_errors.read_token(project.pr_token_file)

                # Re-approval with a PR still believed open: ask Gitea before
                # creating a second one — a blind POST /pulls 409s and fails the
                # story even though the PR is alive (incident 6a438b3d). The PR
                # is reused as-is; closed/merged (or a get_pull error) falls
                # through to create_pull as before.
                if story.pr_index is not None:
                    try:
                        existing = forge_for(project).get_pull(
                            base_url=project.pr_api_base,
                            repo=project.pr_repo,
                            token=token,
                            index=story.pr_index,
                        )
                    except forge_errors.PullRequestError:
                        existing = None
                    if existing is not None and existing.get("state") == "open":
                        reused_pr = True
                        pr_url = story.pr_url
                        pr_index = story.pr_index
                if not reused_pr:
                    try:
                        html_url, pr_index = forge_for(project).create_pull(
                            base_url=project.pr_api_base,
                            repo=project.pr_repo,
                            token=token,
                            head=branch,
                            base_branch=story_target_branch(db, story) or project.pr_base_branch,
                            title=story.title or story_id,
                            body=f"Fubala story {story_id} approved by {approved_by or 'human'}",
                        )
                        pr_url = forge_for(project).public_pr_url(
                            html_url,
                            api_base=project.pr_api_base,
                            web_base=project.pr_web_base,
                            repo=project.pr_repo,
                            index=pr_index,
                        )
                    except forge_errors.PullRequestConflictError:
                        # 409 "already exists": find the open PR for this head
                        # and adopt it. No open PR found (or the lookup itself
                        # failed) falls into the path below: an unreachable
                        # remote or forge parks in human_review, only local
                        # refusals fail the story; 409 response either way.
                        found: tuple[str, int] | None = None
                        try:
                            found = forge_for(project).find_open_pull(
                                base_url=project.pr_api_base,
                                repo=project.pr_repo,
                                token=token,
                                head=branch,
                            )
                        except forge_errors.PullRequestError:
                            found = None
                        if found is None:
                            raise
                        resolved_409 = True
                        found_url, pr_index = found
                        pr_url = forge_for(project).public_pr_url(
                            found_url,
                            api_base=project.pr_api_base,
                            web_base=project.pr_web_base,
                            repo=project.pr_repo,
                            index=pr_index,
                        )
    except workspaces.ForeignCommitsError as e:
        message = (
            f"land refused: remote {branch} has commits Fubala did not write ({e.remote_tip})"
        )
        story.status = StoryStatus.HUMAN_REVIEW
        story.error = message
        story.land_state = None
        record_event(
            db,
            story_id,
            "note",
            {
                "delivery": "push",
                "remote_tip": e.remote_tip,
                "local_head": e.local_head,
                "foreign_commits": True,
                "error": message,
            },
        )
        _commit_and_publish(
            db,
            story,
            "status",
            {
                "from": prev,
                "to": story.status,
                "approved_by": approved_by,
                "pushed": False,
                "error": message,
            },
        )
        raise HTTPException(status_code=409, detail=message) from e
    except workspaces.NoOwnWorkError:
        _refuse_no_work(db, story, prev, approved_by)
    except (workspaces.WorkspaceError, forge_errors.PullRequestError) as e:
        # an unreachable remote or forge parks for a retry; only local
        # refusals still fail the story
        message = str(e)
        unreachable = isinstance(
            e, (workspaces.RemoteError, forge_errors.PullRequestError)
        )
        if unreachable:
            story.status = StoryStatus.HUMAN_REVIEW
            story.error = f"land failed: push failed: {message}"
        else:
            if finish.set_final(
                db, story, StoryStatus.FAILED, unmerged=finish.unmerged_work(db, story)
            ):
                story.error = message
            else:
                story.status = StoryStatus.HUMAN_REVIEW
                story.error = f"{finish.UNMERGED_FAILED}{message}"
        # persist the head now that it is known: the reconcile sweep needs
        # proof the story produced a commit, and the note alone is a weak
        # (and unindexed) place to keep it
        # a push that raised leaves the remote tip unchanged: keep the sha
        # Fubala last wrote, or the next push reads its own tip as foreign
        story.pushed_sha = pushed_sha or story.pushed_sha
        story.land_state = None
        record_event(
            db,
            story_id,
            "note",
            {
                "delivery": "push",
                "pushed_sha": pushed_sha or None,
                "error": message,
                "remote_branch": branch,
            },
        )
        _commit_and_publish(
            db,
            story,
            "status",
            {
                "from": prev,
                "to": story.status,
                "approved_by": approved_by,
                "pushed": False,
                "error": story.error,
            },
        )
        raise HTTPException(status_code=409, detail=f"push failed: {message}") from e

    if merge_train_on:
        # Merge train: no PR here. The story joins the forming batch and the
        # worktree is KEPT (a bounced member's work is the coder's input).
        from .. import train as train_module

        train_module.join(db, project, story, prev, approved_by, pushed_sha)
        return _story_out(story, _project_executor(db, story), story_target_branch(db, story))

    record_event(
        db,
        story_id,
        "note",
        {
            "delivery": "push",
            "pushed_sha": pushed_sha,
            "pr_url": pr_url,
            "pr_index": pr_index,
            "reused_pr": reused_pr,
            "resolved_409": resolved_409,
        },
    )
    if pr_index is not None:
        # A pull request is open: the story is NOT done. It sits in landing
        # until the poller sees the PR merged (then done) or the land fails
        # (then back to this gate with the reason). The PR facts are
        # persisted here so a restart resumes the watch from the DB.
        story.pr_url = pr_url
        story.pr_index = pr_index
        story.pushed_sha = pushed_sha or None
        story.land_state = None
        if (reused_pr or resolved_409) and pushed_sha:
            # no new commit: the head may still carry an old red result
            try:
                red = forge_for(project).combined_status(
                    project.pr_api_base, project.pr_repo, token, pushed_sha
                ) == "failure"
            except forge_errors.PullRequestError as e:
                _remote_down(db, story, prev, approved_by, str(e))
            if red:
                db.add(story)
                db.commit()
                out = _update_branch_and_reland(
                    db, story, project, approved_by, approve=True
                )
                workspaces.discard(project.root, story_id)
                return out
        story.status = StoryStatus.LANDING
        story.error = None
        out = _commit_and_publish(
            db,
            story,
            "status",
            {
                "from": prev,
                "to": story.status,
                "approved_by": approved_by,
                "pushed": True,
                "pushed_sha": pushed_sha,
                "pr_url": pr_url,
                "pr_index": pr_index,
                "landing": True,
            },
        )
        # the branch lives on the remote now — cleanup matches merge mode
        workspaces.discard(project.root, story_id)
        return out
    story.pushed_sha = pushed_sha or story.pushed_sha
    proof = finish.prove_sha(db, story)
    if proof.ok is None:
        _remote_down(db, story, prev, approved_by, "cannot read the remote target")
    if not finish.set_final(db, story, StoryStatus.DONE, proof=proof):
        error = (
            f"land failed: branch {branch} pushed, not merged into {proof.branch}; "
            "merge it, then approve again"
            if proof.why == "unmerged"
            else proof.error
        )
        return _park_gate(db, story, prev, approved_by, error)
    story.error = None
    story.land_state = None
    out = _commit_and_publish(
        db,
        story,
        "status",
        {
            "from": prev,
            "to": story.status,
            "approved_by": approved_by,
            "pushed": True,
            "pushed_sha": pushed_sha,
            "pr_url": pr_url,
        },
    )
    # the branch lives on the remote now — cleanup matches merge mode
    workspaces.discard(project.root, story_id)
    # NOTE: no self-update here. workspaces.head(project.root) would report
    # the LOCAL checkout's sha, which push mode never advances — restarting
    # on it would roll the server back to pre-story code.
    return out


def _spawn_self_update(info: dict, background_tasks: BackgroundTasks) -> None:
    """Detached helper restarts the server on the merged code; this process
    then steps aside (after the response has been sent)."""
    import subprocess
    import sys

    from ..config import get_settings

    # stderr lands in the helper's own log path — a silent spawn is undebuggable
    spawn_log = open("/tmp/fubala-selfupdate-spawn.log", "ab")
    argv = [
        sys.executable, "-m", "app.selfupdate",
        "--port", str(info.get("port") or get_settings().port),
        # bind host: caller passes the setting explicitly; fall back to the
        # env so the helper never restarts onto a different interface
        "--host", str(info.get("host") or get_settings().host),
    ]
    if info.get("old_pid") is not None:
        argv += ["--old-pid", str(info["old_pid"])]
    argv += [
        "--repo", info["repo"],
        "--db", info["db"],
        "--story", info["story"],
        "--merge-sha", info["merge_sha"],
        "--backend-dir", info["backend_dir"],
    ]
    subprocess.Popen(
        argv,
        cwd=info["backend_dir"],
        stdout=spawn_log,
        stderr=spawn_log,
        start_new_session=True,
    )

    def _step_aside(delay: float = 1.5) -> None:
        time.sleep(delay)
        os.kill(os.getpid(), signal.SIGTERM)

    background_tasks.add_task(_step_aside)


def _close_discarded_pr(forge, api_base: str, repo: str, token_file: str, pr_index: int) -> bool:
    """Comment on and close a still-open PR of a discarded story; True when it
    was closed. Forge failures are a 502. Call outside any DB session."""
    from ..guardrails import redact_secrets

    try:
        token = forge_errors.read_token(token_file)
        info = forge.get_pull(api_base, repo, token, pr_index)
        if info.get("state") == "open" and not info.get("merged"):
            forge.create_pull_comment(
                api_base,
                repo,
                token,
                pr_index,
                body="Discarded in Fubala — closing without merging.",
            )
            forge.close_pull(api_base, repo, token, pr_index)
            return True
    except (forge_errors.PullRequestError, OSError) as e:
        raise HTTPException(
            status_code=502,
            detail=f"could not close the pull request: {redact_secrets(str(e))}",
        ) from e
    return False


@router.post("/{story_id}/discard", response_model=StoryOut)
def discard_story(
    story_id: str, request: Request, payload: DiscardBody | None = None
) -> StoryOut:
    """Throw away the executed changes: drop the worktree/branch, story returns
    to backlog for reconsideration.

    Unmerged code is thrown away only with a `reason` (422), by a human or the
    project coordinator (403), and stays readable in a discard record
    (GET /stories/{id}/discards). A diff that cannot be saved gives 409 and
    nothing is removed.

    Works from human_review (with a pinned base_ref — the executed-work gate)
    and from failed (a cancelled story carries its wip commit on
    fubala/<id>). Discarding a failed story FORFEITS the reconcile sweep's
    self-heal: if the branch had actually merged on the remote, the sweep
    would have marked the story done — after a discard the branch is gone and
    that can no longer happen (the sweep skips deleted branches gracefully).
    """
    from ..forge import forge_for

    payload = payload or DiscardBody()
    pr_index: int | None = None
    pr_closed = False
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        refuse_agent_on_cycle(db, story, request)
        if story.status not in {StoryStatus.HUMAN_REVIEW, StoryStatus.FAILED} or not story.base_ref:
            raise HTTPException(
                status_code=409,
                detail="only executed stories in human review or failed can be discarded",
            )
        project = db.get(Project, story.project_id) if story.project_id else None
        if (
            story.pr_index is not None
            and project is not None
            and all((project.pr_api_base, project.pr_repo, project.pr_token_file))
        ):
            pr_index = int(story.pr_index)
            forge = forge_for(project)
            api_base, repo, token_file = project.pr_api_base, project.pr_repo, project.pr_token_file
        project_id = story.project_id
    engine = request.app.state.engine
    discards.record(
        engine, story_id, action="discard", request=request,
        by=payload.by, reason=payload.reason, replaced_by=payload.replaced_by,
    )  # fmt: skip
    if pr_index is not None:
        # forge calls run outside the DB session (pool rule)
        pr_closed = _close_discarded_pr(forge, api_base, repo, token_file, pr_index)
    project_root = story_project_root(engine, project_id)
    if project_root:
        try:
            removed = discards.remove(engine, story_id, project_root)
        except workspaces.WorkspaceError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        if not removed:
            raise HTTPException(status_code=409, detail=CODE_CHANGED_DETAIL)
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        if story.status not in {StoryStatus.HUMAN_REVIEW, StoryStatus.FAILED} or not story.base_ref:
            raise HTTPException(
                status_code=409,
                detail="only executed stories in human review or failed can be discarded",
            )
        prev = story.status
        story.status = StoryStatus.BACKLOG
        story.base_ref = None
        finish.clear_approval(story)
        # a fresh execution re-pins base_ref from scratch: the old code-gate
        # reject marker would otherwise park the next run for changes that
        # were thrown away with the branch
        story.code_reject_head = None
        blocked_payloads = []
        for candidate in db.exec(
            select(Story).where(Story.status == StoryStatus.BLOCKED)
        ).all():
            if story_id not in json.loads(candidate.depends_on or "[]"):
                continue
            candidate.error = f"dependency discarded: {story.title}"
            candidate.updated_at = utcnow()
            db.add(candidate)
            record_event(
                db,
                candidate.id,
                "status",
                {
                    "from": StoryStatus.BLOCKED,
                    "to": StoryStatus.BLOCKED,
                    "blocked_on": story_id,
                    "block_kind": "discarded",
                    "error": candidate.error,
                },
            )
            record_event(
                db,
                candidate.id,
                "note",
                {
                    "blocked_on": story_id,
                    "block_kind": "discarded",
                    "reason": candidate.error,
                    "feedback": False,
                },
            )
            blocked_payloads.append(story_payload(candidate))
        if pr_index is not None:
            record_event(
                db,
                story_id,
                "note",
                {
                    "discarded": True,
                    "pr_index": pr_index,
                    "pr_closed": pr_closed,
                    "feedback": False,
                },
            )
        gate_decisions.record(
            db, story_id, "discard", "code", payload.by, actor_fields(request),
            reason=payload.reason,
        )  # fmt: skip
        out = _commit_and_publish(
            db,
            story,
            "status",
            with_actor_role({"from": prev, "to": story.status, "discarded": True}, request),
        )
        for payload in blocked_payloads:
            bus.publish("story", {"story": payload})
        return out


@router.post("/{story_id}/reject", response_model=StoryOut)
def reject_story(story_id: str, payload: RejectBody, request: Request) -> StoryOut:
    """human_review -> queued with feedback; the next spec run sees the reason.

    A code-gate reject (base_ref set: the story has executed work) also pins
    `code_reject_head` so the rerun can prove the coder actually reacted —
    a round that commits nothing parks at the human gate instead of being
    reviewed as if the human's objection had been addressed."""
    # always rework; a future story-ending reject mode must call refuse_agent_on_cycle
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        _refuse_task(story)
        if story.status != StoryStatus.HUMAN_REVIEW:
            raise HTTPException(
                status_code=409,
                detail=f"only stories in human review can be rejected (story is {story.status})",
            )
        project_id, base_ref, pushed_sha = story.project_id, story.base_ref, story.pushed_sha
    # pool rule: no git (and no nested session) while a DB session is open
    head = None
    if base_ref:
        project_root = story_project_root(request.app.state.engine, project_id)
        if project_root:
            try:
                # a landed-and-discarded push branch has no local head: the
                # pushed commit is the head the rerun must move past. A
                # branch an old reject reset to main lacks the pushed work:
                # pushed_sha is the head then too
                head = workspaces.branch_head(project_root, story_id)
                if pushed_sha and not (
                    head and workspaces.branch_contains(project_root, story_id, pushed_sha)
                ):
                    head = pushed_sha
                head = head or None
            except workspaces.WorkspaceError:
                # an unreadable repo must never block the reject itself
                head = pushed_sha or None
        else:
            head = pushed_sha or None
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        _refuse_task(story)
        # re-check: the story may have moved on during the git reads
        if story.status != StoryStatus.HUMAN_REVIEW:
            raise HTTPException(
                status_code=409,
                detail=f"only stories in human review can be rejected (story is {story.status})",
            )
        gate = "code" if story.base_ref else "spec"
        if gate == "code":
            story.code_reject_head = head
        prev = story.status
        story.status = StoryStatus.QUEUED
        story.queued_at = utcnow()
        # Reject permanence: a human rejection at EITHER gate permanently
        # disables the auto gates for this story (PATCH can never clear it —
        # update_story never writes this column).
        story.human_rejected = True
        finish.clear_approval(story)
        story.approved_by = None
        gate_decisions.record(
            db, story.id, "reject", gate, payload.by, actor_fields(request),
            reason=payload.reason,
        )  # fmt: skip
        # the gate marker rides as a SEPARATE event: the reason event must
        # stay exactly {reason, by} so `_reject_feedback` / `prev_feedback`
        # never mistake bookkeeping for a gripe. Both must be recorded before
        # the commit: a pickup can follow it at once
        if gate == "code":
            record_event(
                db,
                story.id,
                "note",
                {
                    "code_reject": True,
                    "gate": "code",
                    "by": payload.by,
                    "head": story.code_reject_head or "",
                },
            )
        record_event(db, story.id, "note", {"reason": payload.reason, "by": payload.by})
        _commit_and_publish(db, story, "status", {"from": prev, "to": story.status})
        return _effective_out(db, story)


# ---- operator retry / re-spec -----------------------------------------


# stages an operator may retry into; each maps onto a StoryStatus the
# scheduler already knows how to route (see runner._tick). `landing` re-arms
# the push+PR poller for a story that failed around its PR — it carries a
# `pr_index` guard in retry_story (nothing to watch without one).
RETRY_STAGES = {
    "ai_review": StoryStatus.AI_REVIEW,
    "human_review": StoryStatus.HUMAN_REVIEW,
    "executing": StoryStatus.EXECUTING,
    "queued": StoryStatus.QUEUED,
    "landing": StoryStatus.LANDING,
}

CODE_CHANGED_DETAIL = "the story's code changed during this action, nothing was removed: retry"
RETRYABLE_STATUSES = {
    StoryStatus.FAILED,
    StoryStatus.BLOCKED,
    StoryStatus.BACKLOG,
    StoryStatus.QUEUED,
}


# Only _cascade_failure writes this prefix (runner.py), so it marks a story
# that failed for no reason of its own. Matched as a PREFIX, never against the
# parent title inside it: with two failed parents the error names whichever
# failed FIRST, so an exact-title match would only ever restore on that one
# parent's retry (the v4 defect).
CASCADE_ERROR_PREFIX = "dependency failed: "


def _cascade_restore_target(db: Session, dependent: Story) -> str | None:
    """The status a cascade-failed dependent goes back to, or None when it
    must stay failed.

    Every condition is stated positively; ANY miss means left failed:
      - still `failed` with the cascade error prefix (its own failure, a
        cancel, an infra error or an untouched cascade never restores);
      - its last `to=failed` status event exists and came from backlog or
        queued — exactly what the cascade writes, nothing else is guessed;
      - no status event AFTER it (the story moved on its own: retried,
        re-queued, cancelled);
      - no `{"edited": True}` note event after it (a PATCH touched the story;
        a plain POST /notes note does NOT disqualify);
      - no dependency of it is failed right now (a second failed parent keeps
        it correctly failed until that parent is retried too).
    """
    if dependent.status not in (StoryStatus.FAILED, StoryStatus.BLOCKED):
        return None
    if not (dependent.error or "").startswith(CASCADE_ERROR_PREFIX):
        return None
    events = db.exec(
        select(StoryEvent)
        .where(StoryEvent.story_id == dependent.id)
        .order_by(StoryEvent.id)
    ).all()
    cascade = None
    for event in reversed(events):
        if event.kind == "status" and read_event_data(event.data).get("to") in (
            StoryStatus.FAILED,
            StoryStatus.BLOCKED,
        ):
            cascade = event
            break
    if cascade is None:
        return None
    cascade_data = read_event_data(cascade.data)
    restored = cascade_data.get("resume_to") or cascade_data.get("from")
    if restored not in (StoryStatus.BACKLOG, StoryStatus.QUEUED):
        return None
    for event in events:
        if event.kind == "status" and event.id > cascade.id:
            return None  # it moved after the cascade
        if (
            event.kind == "note"
            and event.id > cascade.id
            and read_event_data(event.data).get("edited") is True
        ):
            return None  # PATCHed since the cascade
    for dep_id in json.loads(dependent.depends_on or "[]"):
        dep = db.get(Story, dep_id)
        if dep is not None and dep.status in (
            StoryStatus.FAILED,
            StoryStatus.BLOCKED,
        ):
            return None
    return restored


def _reopen_cascade_dependents(
    db: Session, retried: Story, _visited: set[str] | None = None
) -> None:
    """Undo a dependency cascade for the dependents that only failed because
    of `retried` (a failed story just retried or re-queued by an operator).

    Depth-first, same session: a restored dependent is itself a parent, so its
    own cascade victims come back too. Touched dependents (PATCHed, or moved
    on their own since the cascade) and dependents still blocked by another
    failed parent stay failed — and a dependent left failed is never recursed
    into (its own dependents keep their failure until it is retried).
    """
    visited = _visited if _visited is not None else set()
    visited.add(retried.id)
    for dependent_id in unblock.dependent_ids(db, {retried.id}):
        if dependent_id in visited:
            continue
        dependent = db.get(Story, dependent_id)
        if dependent is None:
            continue
        restored = _cascade_restore_target(db, dependent)
        if restored is None:
            continue
        previous = dependent.status
        dependent.status = restored
        dependent.error = None
        _commit_and_publish(
            db,
            dependent,
            "status",
            {"from": previous, "to": restored, "reopened": True},
        )
        record_event(
            db,
            dependent.id,
            "note",
            {"reopened": f"re-opened: {retried.title} was retried"},
        )
        _reopen_cascade_dependents(db, dependent, visited)


def _is_review_again(story: Story, stage: str) -> bool:
    """Retry to ai_review from the human gate, not from a parked story."""
    return (
        stage == "ai_review"
        and story.status == StoryStatus.HUMAN_REVIEW
        and not finish.is_parked(story)
    )


def _refuse_review_again(db: Session, story: Story) -> None:
    """Only an INCOMPLETE code review can be run again from the human gate."""
    project = db.get(Project, story.project_id) if story.project_id else None
    if not story.base_ref:
        detail = "story has no code to review"
    elif story.ai_verdict != "incomplete":
        detail = (
            "only an INCOMPLETE review can be run again "
            f"(verdict is {story.ai_verdict or 'missing'})"
        )
    elif effective_execution(story, project.executor if project else None) == (
        StoryExecution.EXTERNAL
    ):
        detail = "the review cannot be run again for externally executed stories"
    elif (story.land_state or "").startswith("approving:"):
        detail = "an approve is in flight"
    else:
        return
    raise HTTPException(status_code=409, detail=detail)


def _refuse_changed_tree(engine, story_id: str, project_id: str | None, verify: str | None) -> None:
    """409 unless the worktree still holds the tree verify passed: the runner's
    comparison after verify. Git runs outside any session (pool rule)."""
    wt = workspaces.worktree_path(_retry_project_root(engine, project_id), story_id)
    try:
        tree = workspaces.worktree_tree(wt)  # raises for a missing worktree
        same = not workspaces.merge_in_progress(wt) and (
            verify is None or tree == json.loads(verify)["tree"]
        )
    except (workspaces.WorkspaceError, OSError, ValueError, KeyError, TypeError):
        same = False
    if not same:
        raise HTTPException(
            status_code=409,
            detail="the tree is not the one verify passed: reject the story instead",
        )


def _refuse_retry(db: Session, story: Story, stage: str, fresh_branch: bool) -> None:
    """Every retry refusal that reads the story, in order. Read-only.
    `fresh_branch=True` means only the checks that precede the project root;
    `False` means the full plain list."""
    _refuse_task(story)
    if not fresh_branch and story.status == StoryStatus.PROPOSED:
        raise HTTPException(status_code=409, detail=PROPOSAL_DETAIL)
    if _is_review_again(story, stage):
        _refuse_review_again(db, story)
    elif not finish.is_parked(story) and (
        story.status not in RETRYABLE_STATUSES or story.status == StoryStatus.PROPOSED
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                f"only failed, backlog or queued stories can be retried "
                f"(story is {story.status})"
            ),
        )
    if fresh_branch:
        project = db.get(Project, story.project_id) if story.project_id else None
        if effective_execution(story, project.executor if project else None) == (
            StoryExecution.EXTERNAL
        ):
            raise HTTPException(
                status_code=409,
                detail="fresh_branch is not available for externally executed stories",
            )
        return
    if stage == "landing" and story.pr_index is None:
        raise HTTPException(status_code=409, detail="story has no pull request")
    if stage == "landing" and not story.approved_sha:
        raise HTTPException(
            status_code=409,
            detail="story has no approved commit: retry with stage human_review "
            "and approve again",
        )
    if story.status == StoryStatus.BACKLOG:
        _refuse_planned_epic_queue(db, story)
    if not (story.spec or "").strip() and stage in ("executing", "ai_review", "human_review"):
        raise HTTPException(
            status_code=409,
            detail="story has no spec: use respec_story (or retry with stage queued)",
        )


def _retry_project_root(engine, project_id: str | None) -> str:
    """The retried story's project root, or 409. Opens its own session."""
    project_root = story_project_root(engine, project_id)
    if not project_root:
        raise HTTPException(status_code=409, detail="no project root configured")
    return project_root


def _fresh_branch_reset(story_id: str, payload: RetryBody, request: Request) -> dict:
    """retry's fresh_branch half: close the PR, drop the story's branch and
    resolve the target tip it restarts from. Touches no DB row; the retry's
    own session applies the result. Git and forge calls run outside any
    session (pool rule)."""
    from ..forge import forge_for, project_push_env
    from ..guardrails import redact_secrets

    engine = request.app.state.engine
    pr: tuple | None = None
    sync_env: dict[str, str] | None = None
    with session_scope(engine) as db:
        story = _get_story(db, story_id)
        _refuse_retry(db, story, payload.stage, True)
        project = db.get(Project, story.project_id) if story.project_id else None
        old_base_ref = story.base_ref
        project_id = story.project_id
        target = story_target_branch(db, story)
        delivery = (project.delivery if project else None) or ProjectDelivery.MERGE
        repo_row = (
            db.get(Repo, project.primary_repo_id) if project and project.primary_repo_id else None
        )
        if repo_row is not None:
            db.expunge(repo_row)
        sync_env = project_push_env(project) if project is not None else None
        if (
            story.pr_index is not None
            and project is not None
            and all((project.pr_api_base, project.pr_repo, project.pr_token_file))
        ):
            pr = (
                forge_for(project),
                project.pr_api_base,
                project.pr_repo,
                project.pr_token_file,
                int(story.pr_index),
            )
    project_root = _retry_project_root(engine, project_id)
    try:
        new_base_ref = workspaces.resolve_target_tip(
            project_root, target, delivery=delivery, repo_row=repo_row, extra_env=sync_env
        )
    except workspaces.WorkspaceError as e:
        raise HTTPException(
            status_code=502, detail=f"could not resolve the target tip: {redact_secrets(str(e))}"
        ) from e
    if delivery == ProjectDelivery.PUSH:
        # commits only the remote has must be in the recorded diff
        branch = f"fubala/{story_id}"
        if workspaces.fetch_branch(project_root, branch, repo_row, sync_env) is None:
            raise HTTPException(
                status_code=502, detail=f"could not read {branch} on the remote"
            )
    discards.record(
        engine, story_id, action="retry_fresh_branch", request=request,
        by=payload.by, reason=payload.reason, replaced_by=payload.replaced_by,
    )  # fmt: skip
    if pr is not None:
        _close_discarded_pr(*pr)
    with Session(engine) as db:
        subject = discards.load(db, story_id, project_root)
    if discards.pending(subject):
        raise HTTPException(status_code=409, detail=CODE_CHANGED_DETAIL)
    try:
        workspaces.reset_story_branch(
            project_root, story_id, delivery=delivery, repo_row=repo_row, extra_env=sync_env
        )
    except workspaces.WorkspaceError as e:
        raise HTTPException(
            status_code=409, detail=f"could not reset the branch: {redact_secrets(str(e))}"
        ) from e
    return {"old_base_ref": old_base_ref, "new_base_ref": new_base_ref}


def _retry_preflight(engine, story_id: str, stage: str, fresh_branch: bool) -> None:
    """Every refusal retry_story can raise from the story, in the order it
    raises them, with no side effect. Runs before _fresh_branch_reset so a
    refused retry has not touched the branch, the PR or the worktree. The fresh
    path keeps its own order: _refuse_retry's fresh checks, then the project
    root, then the plain list. Read-only; story_project_root opens its own
    session, so it runs outside any."""
    if fresh_branch:
        with session_scope(engine) as db:
            story = _get_story(db, story_id)
            _refuse_retry(db, story, stage, True)
            project_id = story.project_id
        _retry_project_root(engine, project_id)
    with session_scope(engine) as db:
        _refuse_retry(db, _get_story(db, story_id), stage, False)


def _spec_phase_fail(db, story: Story) -> bool:
    """True when the story's last failure was a deliberate fail in its spec
    phase: only the newest `deliberate_fail` note counts."""
    if story.status != StoryStatus.FAILED or story.fail_kind != "deliberate":
        return False
    return _latest_note_value(db, story.id, "deliberate_fail", {"phase": 1}) == {"phase": "spec"}


@router.post("/{story_id}/retry", response_model=StoryOut)
def retry_story(story_id: str, payload: RetryBody, request: Request) -> StoryOut:
    """Resume a failed/backlog/queued story at a chosen pipeline stage.

    `stage` selects where the story re-enters the pipeline; `base_ref` and
    `spec` are kept intact so the scheduler routes from there:
      - `ai_review` + base_ref -> code review only (the coder run is not
        repeated, its worktree is reused as-is)
      - `executing` + base_ref -> coder re-run in the existing worktree
        (partial work is preserved; the retry note's reason reaches the coder)
      - `queued` -> re-route per base_ref (spec pipeline when no worktree
        exists yet, coder pipeline when one does)
      - `human_review` -> straight to the human gate; a failed verify still
        409s the merge there (override_verify on /approve is that path)

    `landing` needs a pull request and the approved commit; without one it
    answers 409 (retry with `human_review` and approve again).

    `stage=queued` with an existing spec reuses that spec; use
    POST /stories/{id}/re-spec to get a fresh spec.

    A story with an empty spec never enters executing: `stage=queued` routes
    it to spec generation (base_ref, spec history and events are kept), and
    `executing`, `ai_review` and `human_review` answer 409 naming respec_story.

    A story whose last fail was a deliberate fail in its spec phase answers
    409 at every stage ("failed in its spec phase: use respec_story"), before
    anything is reset: it needs a fresh spec, not a coder run.

    Worktree liveness: a failed coder run may still hold its worktree —
    retrying to `executing`/`ai_review` reuses it on purpose, preserving
    partial work. Call /re-spec (or /discard) first to start clean.

    Run review again: `ai_review` also accepts a human_review story whose code
    review ended INCOMPLETE (not externally executed, no approve in flight).
    It needs a `reason` (400 when blank) and the tree verify passed (409 else:
    reject the story instead); no coder run and no new verify.

    Guarded to failed/backlog/queued, that INCOMPLETE case, and a human_review story parked with
    "failed with unmerged work: ..." (it may not be failed; any stage, and
    `human_review` clears the error so it can be approved): in-flight statuses
    belong to the runner's own task set, and done is terminal."""
    stage = payload.stage.strip().lower()
    if stage not in RETRY_STAGES:
        raise HTTPException(
            status_code=400,
            detail=f"stage must be one of {sorted(RETRY_STAGES)} (got {payload.stage!r})",
        )
    with session_scope(request.app.state.engine) as db:
        early = db.get(Story, story_id)
        if early is not None and _spec_phase_fail(db, early):
            raise HTTPException(
                status_code=409,
                detail="failed in its spec phase: use respec_story",
            )
    fresh: dict | None = None
    if payload.fresh_branch and stage not in ("queued", "executing"):
        raise HTTPException(
            status_code=400,
            detail="fresh_branch needs stage queued or executing",
        )
    _retry_preflight(request.app.state.engine, story_id, stage, bool(payload.fresh_branch))
    reason = (payload.reason or "").strip()
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        review_again = _is_review_again(story, stage)
        project_id, verify = story.project_id, story.verify_result
    if review_again:
        if not reason:
            raise HTTPException(status_code=400, detail="a reason is required")
        _refuse_changed_tree(request.app.state.engine, story_id, project_id, verify)
    if payload.fresh_branch:
        fresh = _fresh_branch_reset(story_id, payload, request)
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        # False even for fresh_branch: the branch is already reset, so no EXTERNAL check here.
        _refuse_retry(db, story, stage, False)
        prev = story.status
        no_spec = not (story.spec or "").strip()
        story.status = RETRY_STAGES[stage]
        # retry clears the failure bookkeeping but keeps base_ref/spec: the
        # scheduler uses them to route. land_state too — a stale conflict
        # stamp would let the poller skip its fresh verdict.
        story.error = None
        story.land_state = None
        if stage == "landing":
            story.no_code_reason = None  # the landing proves the kept approval
        else:
            finish.clear_approval(story)
        if fresh is not None:
            story.base_ref = fresh["new_base_ref"]
            story.code_reject_head = None
            story.pr_index = None
            story.pr_url = None
            story.pushed_sha = None
            record_event(
                db,
                story.id,
                "branch_reset",
                {
                    "old_base_ref": fresh["old_base_ref"],
                    "new_base_ref": fresh["new_base_ref"],
                    "by": payload.by,
                },
            )
        if story.status == StoryStatus.QUEUED:
            story.queued_at = utcnow()
        if stage == "human_review":
            gate_decisions.record(
                db, story.id, "retry", "code" if story.base_ref else "spec", payload.by,
                actor_fields(request), reason=payload.reason,
            )  # fmt: skip
        out = _commit_and_publish(
            db, story, "status", {"from": prev, "to": story.status, "retry": True}
        )
        record_event(
            db,
            story.id,
            "note",
            {
                "reason": (
                    "operator retry from stage queued; routed to spec generation: "
                    "story has no spec"
                    if no_spec and stage == "queued"
                    else f"operator retry from stage {stage}"
                    + (f": {reason}" if review_again else "")
                ),
                "by": payload.by,
                "feedback": False,
            },
        )
        # the retry that revived this story also revives the dependents the
        # cascade failed over it (untouched ones only — see the helper)
        _reopen_cascade_dependents(db, story)
        return out


@router.post("/{story_id}/retry-land", response_model=StoryOut)
def retry_land(story_id: str, request: Request, payload: RetryLandBody | None = None) -> StoryOut:
    """Re-arm a stalled push+PR landing: ask Gitea to update the PR's branch
    from its base (the usual fix for a conflict the base introduced), clear the
    failure reason, and put the story back in `landing` for the poller.

    Only for stories that carry a PR (pr_index set) and sit at the gate
    (human_review) or are still landing — done/failed/backlog have nothing to
    retry, and a story without a PR was never on the landing path. Approving
    again at the gate is the other half of the same recovery (idempotent
    re-land; on a red head it takes this same path), but this endpoint exists
    so an operator (or MCP agent) can retry WITHOUT re-pushing a branch that
    already carries the work.

    A story parked with "failed with unmerged work: ..." answers 409: retry it
    first (retry_story)."""
    payload = payload or RetryLandBody()
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        if finish.is_parked(story):
            raise HTTPException(status_code=409, detail=PARKED_DETAIL)
        if story.pr_index is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "story has no pull request to retry — only push+PR stories "
                    "can retry a landing"
                ),
            )
        if story.status not in (StoryStatus.LANDING, StoryStatus.HUMAN_REVIEW):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"only landing or human-review stories can retry a land "
                    f"(story is {story.status})"
                ),
            )
        project = db.get(Project, story.project_id) if story.project_id else None
        if project is None or not all(
            (project.pr_api_base, project.pr_repo, project.pr_token_file)
        ):
            raise HTTPException(
                status_code=409,
                detail="pull request configuration is incomplete on this project",
            )
        return _update_branch_and_reland(db, story, project, payload.by)


def _update_branch_and_reland(
    db: Session, story: Story, project: Project, by: str | None, *, approve: bool = False
) -> StoryOut:
    """Ask Gitea to update the PR branch from its base and put the story back
    in `landing`. A merged PR is simply done; an up-to-date branch reruns CI
    on the current head; any other refusal parks the story at the gate and
    answers 409. A red head is stamped (land_after) so the poller ignores its
    old statuses. Shared by retry-land and the approve of a "main moved" or
    red-head story (`approve`: the status event names the approver)."""
    from ..forge import ForgeUnsupported, forge_for

    def _merged_done(info: dict) -> StoryOut:
        """The PR merged meanwhile: proven, the story is simply done.

        Same shape as the poller's merged path — error and land_state
        cleared, a status event (merged: True) published, 200 to the
        caller."""
        prev = story.status
        proof = finish.prove_pr(
            db, story, info.get("merge_commit_sha"), info.get("head_sha")
        )
        if not finish.set_final(db, story, StoryStatus.DONE, proof=proof):
            _refuse_unproven_merge(db, story, proof)
        story.error = None
        story.land_state = None
        out = _commit_and_publish(
            db,
            story,
            "status",
            {
                "from": prev,
                "to": story.status,
                "retry_land": True,
                "merged": True,
                "pr_index": story.pr_index,
                "pr_url": story.pr_url,
            },
        )
        record_event(
            db,
            story.id,
            "note",
            {
                "delivery": "push",
                "retry_land": True,
                "merged": True,
                "pr_index": story.pr_index,
                "pr_url": story.pr_url,
                "by": by,
            },
        )
        return out

    # A merged PR must never retry: asking Gitea to update a merged
    # branch 422s ("already merged"), which used to become
    # `land failed:` + a 409 (incident 6a438b3d). The decision comes
    # from the PR's state, never from a message string.
    try:
        pre = forge_for(project).get_pull(
            project.pr_api_base,
            project.pr_repo,
            forge_errors.read_token(project.pr_token_file),
            int(story.pr_index),
        )
    except forge_errors.PullRequestError:
        # unreadable PR: fall through to update_branch, which reports
        # the real error on its own
        pre = None
    if pre is not None and pre.get("merged"):
        return _merged_done(pre)

    def _land_failed(message: str) -> None:
        """Park the story at the human gate with the failure reason — the
        shape EVERY land error takes (story.error set, a note event, a
        status commit published); the caller adds the 409 on top. Shared
        by the generic branch below and the rerun/lookup failures inside
        the up-to-date recovery, so a rerun that cannot be asked for is
        booked exactly like any other failed land."""
        story.status = StoryStatus.HUMAN_REVIEW
        story.error = f"land failed: {message}"
        record_event(
            db,
            story.id,
            "note",
            {
                "delivery": "push",
                "retry_land": True,
                "error": message,
                "pr_index": story.pr_index,
            },
        )
        _commit_and_publish(
            db,
            story,
            "status",
            {
                "from": story.status,
                "to": story.status,
                "retry_land": True,
                "error": message,
            },
        )

    approval = {"approved_by": by, "re_land": True} if approve else {}
    # a red head keeps its old statuses: remember them before starting a run
    land_after: str | None = None
    red_head = str((pre or {}).get("head_sha") or story.pushed_sha or "")
    try:
        token = forge_errors.read_token(project.pr_token_file)
        if red_head and forge_for(project).combined_status(
            project.pr_api_base, project.pr_repo, token, red_head
        ) == "failure":
            try:
                statuses = forge_for(project).all_statuses(
                    project.pr_api_base, project.pr_repo, token, red_head
                )
            except ForgeUnsupported:
                statuses = None
            land_after = _land_after_stamp(red_head, utcnow(), statuses)
    except forge_errors.PullRequestError as e:
        _land_failed(str(e))
        raise HTTPException(status_code=409, detail=f"retry-land failed: {e}") from e

    try:
        token = forge_errors.read_token(project.pr_token_file)
        try:
            forge_for(project).update_branch(
                project.pr_api_base, project.pr_repo, token, int(story.pr_index)
            )
        except ForgeUnsupported as e:
            # no branch update on this forge: merge the base into the story
            # branch locally; merged falls through as an accepted update,
            # nothing to merge stays the 409 (the forge has no rerun either),
            # a git failure is a land failure like any other
            try:
                local = _land_local_merge(db, story, project, token)
            except LandParked as p:
                # already parked and published: _land_failed would park twice
                raise HTTPException(status_code=409, detail=p.error) from None
            if local == "conflict":
                _land_conflict_gate(db, story)
                raise HTTPException(
                    status_code=409, detail="retry-land failed: merge conflict"
                ) from None
            if local == "up_to_date" and (pre or {}).get("head_sha"):
                # the base is already in: the up-to-date rerun path below
                # (it needs the head to rerun CI on)
                raise forge_errors.PullRequestUpToDateError(str(e)) from None
            if local in (None, "up_to_date"):
                if land_after:
                    _land_failed(f"retry-land is not supported on this forge: {e}")
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"retry-land is not supported on this forge: {e}",
                ) from None
    except forge_errors.PullRequestError as e:
        # the branch update can still race a just-merged PR (or Gitea
        # may 4xx "already merged" for another reason): re-read the PR
        # — merged means success, not failure
        try:
            post = forge_for(project).get_pull(
                project.pr_api_base,
                project.pr_repo,
                forge_errors.read_token(project.pr_token_file),
                int(story.pr_index),
            )
        except forge_errors.PullRequestError:
            post = None
        if post is not None and post.get("merged"):
            return _merged_done(post)
        if isinstance(e, forge_errors.PullRequestUpToDateError):
            # Gitea refused the update because the PR branch already
            # contains its base (it reports this as a misused 500 with
            # an exact message): nothing moved, so the pre-read head is
            # still current — re-run CI on it and let the poller land
            # the story. Falls into the same shape as the success path
            # (landing, error/land_state cleared); the poller's existing
            # no-CI handling covers a head that has no run at all.
            token = forge_errors.read_token(project.pr_token_file)
            head_sha = (
                (pre or {}).get("head_sha")
                or (post.get("head_sha") if post else None)
                or (red_head if land_after else None)
            )
            rerun_note: dict = {
                "delivery": "push",
                "feedback": False,
                "retry_land": True,
                "up_to_date": True,
                "pr_index": story.pr_index,
            }
            try:
                run_id = (
                    forge_for(project).find_latest_workflow_run(
                        project.pr_api_base,
                        project.pr_repo,
                        token,
                        str(head_sha),
                    )
                    if head_sha
                    else None
                )
                if run_id is None and land_after:
                    # nothing would be running: never claim `landing`
                    message = f"no workflow run found for {head_sha}"
                    _land_failed(message)
                    raise HTTPException(
                        status_code=409, detail=f"retry-land failed: {message}"
                    )
                if run_id is not None:
                    forge_for(project).rerun_workflow_run(
                        project.pr_api_base,
                        project.pr_repo,
                        token,
                        int(run_id),
                    )
            except ForgeUnsupported as unsupported:
                # the forge has no workflow rerun (Azure DevOps: the new
                # head's build policy is the rerun): nothing to retry here
                if land_after:
                    _land_failed(f"retry-land is not supported on this forge: {unsupported}")
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"retry-land is not supported on this forge: {unsupported}",
                ) from None
            except forge_errors.PullRequestError as rerun_error:
                # a rerun Gitea refuses (Actions off, missing rights,
                # unreachable) is a failed land like any other: the same
                # story.error + note + published commit as the generic
                # path below, then the 409 to the caller
                _land_failed(str(rerun_error))
                raise HTTPException(
                    status_code=409,
                    detail=f"retry-land failed: {rerun_error}",
                ) from rerun_error
            rerun_note["run_id"] = run_id
            rerun_note["head_sha"] = str(head_sha) if head_sha else None
            rerun_note["reason"] = (
                f"retry_land: rerun of run {run_id}"
                if run_id is not None
                else "retry_land: no workflow run found"
            )
            record_event(db, story.id, "note", rerun_note)
            prev = story.status
            story.status = StoryStatus.LANDING
            story.error = None
            story.land_state = land_after
            return _commit_and_publish(
                db,
                story,
                "status",
                {
                    **approval,
                    "from": prev,
                    "to": story.status,
                    "retry_land": True,
                    "pr_index": story.pr_index,
                    "pr_url": story.pr_url,
                },
            )
        _land_failed(str(e))
        raise HTTPException(
            status_code=409, detail=f"retry-land failed: {str(e)}"
        ) from e
    prev = story.status
    story.status = StoryStatus.LANDING
    story.error = None
    story.land_state = land_after
    out = _commit_and_publish(
        db,
        story,
        "status",
        {
            **approval,
            "from": prev,
            "to": story.status,
            "retry_land": True,
            "pr_index": story.pr_index,
            "pr_url": story.pr_url,
        },
    )
    record_event(
        db,
        story.id,
        "note",
        {
            "delivery": "push",
            "retry_land": True,
            "pr_index": story.pr_index,
            "pr_url": story.pr_url,
            "by": by,
        },
    )
    return out


def _unland_per_pr(
    request: Request,
    story_id: str,
    by: str,
    pr_index: int,
    forge,
    api_base: str,
    repo: str,
    token_file: str,
) -> StoryOut:
    """Per-PR unland: landing -> human_review, the PR stays open. A PR that
    merged meanwhile finishes the story instead (409)."""
    from ..guardrails import redact_secrets

    # forge calls run outside the DB session (pool rule)
    try:
        info = forge.get_pull(api_base, repo, forge_errors.read_token(token_file), pr_index)
    except (forge_errors.PullRequestError, OSError) as e:
        raise HTTPException(
            status_code=502,
            detail=f"could not read the pull request: {redact_secrets(str(e))}",
        ) from e
    merged = bool(info.get("merged"))
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        if story.status != StoryStatus.LANDING:
            raise HTTPException(
                status_code=409,
                detail=f"only landing stories can be unlanded (story is {story.status})",
            )
        prev = story.status
        if merged:
            proof = finish.prove_pr(
                db, story, info.get("merge_commit_sha"), info.get("head_sha")
            )
            if not finish.set_final(db, story, StoryStatus.DONE, proof=proof):
                _refuse_unproven_merge(db, story, proof)
            story.error = None
            story.land_state = None
            _commit_and_publish(
                db,
                story,
                "status",
                {
                    "from": prev,
                    "to": StoryStatus.DONE,
                    "landing": True,
                    "merged": True,
                    "pr_index": story.pr_index,
                    "pr_url": story.pr_url,
                },
            )
            raise HTTPException(status_code=409, detail="already merged")
        story.status = StoryStatus.HUMAN_REVIEW
        story.error = None
        story.land_state = None
        story.merged = False
        finish.clear_approval(story)
        record_event(
            db,
            story_id,
            "note",
            {"unland": True, "by": by, "pr_index": pr_index, "feedback": False},
        )
        return _commit_and_publish(
            db,
            story,
            "status",
            {
                "from": prev,
                "to": StoryStatus.HUMAN_REVIEW,
                "unland": True,
                "by": by,
                "pr_index": pr_index,
            },
        )


@router.post("/{story_id}/unland", response_model=StoryOut)
def unland_story(
    story_id: str, request: Request, payload: RetryLandBody | None = None
) -> StoryOut:
    """Pull a landing merge-train story back to the human gate.

    An open batch is cancelled as a whole (its PR is closed, every member
    bounces); a batch still forming only loses this story."""
    from .. import train as train_module
    from ..forge import forge_for
    from ..models import TrainBatch, TrainBatchState

    payload = payload or RetryLandBody()
    per_pr = False
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        if story.status != StoryStatus.LANDING:
            raise HTTPException(
                status_code=409,
                detail=f"only landing stories can be unlanded (story is {story.status})",
            )
        if story.pr_index is None and not story.train_batch_id:
            # no PR and no batch: nothing on the forge to undo; the approved
            # branch and worktree stay. A live conflict round is reaped by
            # the next runner pickup.
            if story_id in _APPROVES_IN_FLIGHT:
                raise HTTPException(status_code=409, detail="approve already in flight")
            prev = story.status
            story.status = StoryStatus.HUMAN_REVIEW
            story.land_state = None
            story.error = None
            story.merged = False
            finish.clear_approval(story)
            record_event(
                db,
                story_id,
                "note",
                {
                    "unland": True,
                    "by": payload.by,
                    "pr_index": None,
                    "feedback": False,
                    "reason": "no pull request",
                },
            )
            return _commit_and_publish(
                db,
                story,
                "status",
                {
                    "from": prev,
                    "to": StoryStatus.HUMAN_REVIEW,
                    "unland": True,
                    "by": payload.by,
                    "pr_index": None,
                },
            )
        project = db.get(Project, story.project_id) if story.project_id else None
        per_pr = project is not None and not project.merge_train and not story.train_batch_id
        if per_pr:
            if not (project.pr_api_base and project.pr_repo and project.pr_token_file):
                raise HTTPException(
                    status_code=409, detail="project has no pull-request settings"
                )
            pr_index = int(story.pr_index)
            forge = forge_for(project)
            api_base, repo, token_file = project.pr_api_base, project.pr_repo, project.pr_token_file
    if per_pr:
        return _unland_per_pr(
            request, story_id, payload.by, pr_index, forge, api_base, repo, token_file
        )
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        batch = db.get(TrainBatch, story.train_batch_id) if story.train_batch_id else None
        if batch is None or batch.state == TrainBatchState.MERGED:
            raise HTTPException(
                status_code=409,
                detail="story is not in an unmerged merge-train batch",
            )
        project = db.get(Project, story.project_id) if story.project_id else None
        if project is None:
            raise HTTPException(status_code=409, detail="story has no project")
        try:
            train_module.unland(db, project, story, payload.by)
        except ValueError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        db.refresh(story)
        return _story_out(story, _project_executor(db, story), story_target_branch(db, story))


def _triage_guard(db: Session, story: Story, by: str) -> None:
    """Shared accept/decline guard: state first (409), then coordinator (403)."""
    if story.status != StoryStatus.UNREFINED:
        raise HTTPException(
            status_code=409,
            detail=f"only unrefined stories can be triaged (story is {story.status})",
        )
    project = db.get(Project, story.project_id) if story.project_id else None
    coordinator = (project.coordinator if project else "") or ""
    if coordinator.strip() and by.strip().casefold() != coordinator.strip().casefold():
        raise HTTPException(
            status_code=403, detail="only the project coordinator can triage this story"
        )


def _refuse_live_dependents(db: Session, story_id: str) -> None:
    """409 naming every live dependent (id and title); writes nothing."""
    live = [
        f"{c.id} ({c.title})"
        for c in unblock.live_dependents(db, {story_id}, skip_cancelled=True)
    ]
    if live:
        raise HTTPException(
            status_code=409,
            detail=(
                f"story has live dependents: {', '.join(live)}; "
                f"re-point their depends_on or supersede them first"
            ),
        )


@router.post("/{story_id}/accept", response_model=StoryOut)
def accept_story(story_id: str, payload: AcceptBody, request: Request) -> StoryOut:
    """Coordinator accepts an unrefined story: it moves to backlog, optionally
    with a replaced title, description and acceptance."""
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        _triage_guard(db, story, payload.by)
        edited = []
        for field in ("title", "description", "acceptance"):
            value = getattr(payload, field)
            if value is not None:
                setattr(story, field, value)
                edited.append(field)
        story.status = StoryStatus.BACKLOG
        if story.tier == 2:
            story.tier_decided_by = payload.by
        return _commit_and_publish(
            db,
            story,
            "status",
            {
                "from": StoryStatus.UNREFINED,
                "to": StoryStatus.BACKLOG,
                "accepted": True,
                "by": payload.by,
                "edited": edited,
            },
        )


@router.post("/{story_id}/close-no-code", response_model=StoryOut)
def close_no_code(story_id: str, payload: CloseNoCodeBody, request: Request) -> StoryOut:
    """A person or the coordinator closes a code story that needs no code:
    done with merged=false and the reason."""
    from ..guardrails import redact_secrets

    reason = redact_secrets(payload.reason).strip()
    if not reason:
        raise HTTPException(status_code=422, detail="a reason is required")
    not_in_review = "only stories in human review can be closed (story is {})"
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        if (story.kind or StoryKind.CODE) != StoryKind.CODE:
            raise HTTPException(status_code=409, detail="only code stories close as no code")
        if story.status != StoryStatus.HUMAN_REVIEW:
            raise HTTPException(
                status_code=409,
                detail=not_in_review.format(story.status),
            )
        project = db.get(Project, story.project_id) if story.project_id else None
        require_human_or_coordinator(
            request,
            "close as no code",
            payload.by,
            [project.coordinator if project else ""],
        )
        ctx = finish.no_code_context(db, story)
        base_ref = story.base_ref
    # git runs with no session open (pool rule)
    problem = finish.unlanded(story_id, ctx)
    if problem:
        raise HTTPException(status_code=409, detail=f"cannot close as no code: {problem}")
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        if story.status != StoryStatus.HUMAN_REVIEW:
            raise HTTPException(status_code=409, detail=not_in_review.format(story.status))
        if story.base_ref != base_ref:
            raise HTTPException(
                status_code=409,
                detail="cannot close as no code: the story changed during the check; try again",
            )
        prev = story.status
        finish.set_final(db, story, StoryStatus.DONE, no_code=reason)
        story.error = None
        story.land_state = None
        data = {"no_code": True, "by": payload.by, "no_code_reason": reason}
        record_event(db, story.id, "note", data)
        return _commit_and_publish(
            db,
            story,
            "status",
            with_actor_role({"from": prev, "to": story.status, **data}, request),
        )


@router.post("/{story_id}/confirm-landed", response_model=StoryOut)
def confirm_landed(story_id: str, payload: ConfirmLandedBody, request: Request) -> StoryOut:
    """Coordinator closes a land-failed story whose approved files are on the
    target branch: human_review -> done, naming the merge sha as evidence."""
    not_confirmable = HTTPException(
        status_code=409,
        detail="only a human_review story with a land failed error can be confirmed landed",
    )
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        if story.status != StoryStatus.HUMAN_REVIEW or not (story.error or "").startswith(
            "land failed:"
        ):
            raise not_confirmable
        project = db.get(Project, story.project_id) if story.project_id else None
        coordinator = (project.coordinator if project else "") or ""
        if coordinator.strip() and payload.by.strip().casefold() != coordinator.strip().casefold():
            raise HTTPException(
                status_code=403, detail="only the project coordinator can confirm a landing"
            )
        approved = _approved_files_note(db, story.id)
        if project is None or not project.root or not approved:
            raise HTTPException(
                status_code=409, detail="cannot verify: no project root or approved files note"
            )
        root = project.root
        approved = list(approved)
        sha = payload.merge_sha
        target = story_target_branch(db, story) or project.pr_base_branch or "main"
        ctx = finish.confirm_context(db, story)
        approved_sha = story.approved_sha
    # git runs with no session open (pool rule)
    try:
        landed = workspaces.verify_landed(root, target, sha)
    except workspaces.NotAncestorError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except workspaces.WorkspaceError as e:
        raise HTTPException(status_code=409, detail=f"cannot verify {sha}: {e}") from e
    if not set(approved) & set(landed):
        raise HTTPException(
            status_code=409,
            detail=f"{sha} diff shares no file with the approved files",
        )
    proof = finish.confirm_proof(ctx, sha)
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        if story.status != StoryStatus.HUMAN_REVIEW or not (story.error or "").startswith(
            "land failed:"
        ):
            raise not_confirmable
        if story.approved_sha != approved_sha:
            raise HTTPException(
                status_code=409,
                detail="cannot confirm the landing: the approval changed during the check; "
                "try again",
            )
        prev = story.status
        if not finish.set_final(db, story, StoryStatus.DONE, proof=proof):
            cause = proof.error if proof.ok is False else proof.why
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{sha} does not prove the approved commit "
                    f"{story.approved_sha or 'none'} is on {target}: {cause}"
                ),
            )
        sha = proof.sha
        story.error = None
        story.land_state = None
        record_event(
            db,
            story.id,
            "note",
            {"confirm_landed": True, "sha": sha, "by": payload.by, "note": payload.note},
        )
        _landing_publish(
            db,
            story,
            prev,
            {"from": prev, "to": StoryStatus.DONE, "landing": True, "confirmed_landed": True,
             "by": payload.by},
        )
        db.refresh(story)
        return _story_out(story, _project_executor(db, story), story_target_branch(db, story))


@router.post("/{story_id}/decline", response_model=StoryOut)
def decline_story(story_id: str, payload: DeclineBody, request: Request) -> StoryOut:
    """Coordinator declines an unrefined story: it moves to superseded and the
    redacted reason is stored as a story note the filer sees in get_story."""
    from ..guardrails import redact_secrets

    reason = redact_secrets(payload.reason).strip()
    if not reason:
        raise HTTPException(status_code=400, detail="reason is empty after redaction")
    body = f"Declined: {reason}"
    if len(body.encode("utf-8")) > 8192:
        raise HTTPException(
            status_code=400,
            detail="reason exceeds 8192 bytes (counted after secret redaction)",
        )
    engine = request.app.state.engine

    def check(db: Session) -> Story:
        story = _get_story(db, story_id)
        refuse_agent_on_cycle(db, story, request)
        _triage_guard(db, story, payload.by)
        _refuse_live_dependents(db, story.id)
        return story

    with Session(engine) as db:
        project_id = check(db).project_id
    holds_code = discards.record(
        engine, story_id, action="decline", request=request, by=payload.by, reason=reason
    )
    with session_scope(engine) as db:
        story = check(db)
        db.add(StoryNote(story_id=story.id, body=body, author=payload.by))
        finish.set_final(db, story, StoryStatus.SUPERSEDED)
        if story.tier == 2:
            story.tier_decided_by = payload.by
        out = _commit_and_publish(
            db,
            story,
            "status",
            with_actor_role(
                {"from": StoryStatus.UNREFINED, "to": story.status,
                 "declined": True, "reason": reason, "by": payload.by},
                request,
            ),
        )
        record_event(
            db,
            story.id,
            "note",
            {"declined": True, "reason": reason, "by": payload.by, "feedback": False},
        )
    if holds_code:
        discard_superseded_worktree(engine, story_project_root(engine, project_id), story_id)
    return out


@router.post(
    "/{story_id}/proposal/release",
    response_model=StoryOut,
    dependencies=[Depends(require_human("release proposal", "ask the owner"))],
)
def release_proposal(
    story_id: str, request: Request, payload: ProposalReleaseBody | None = None
) -> StoryOut:
    """Owner releases a parked proposal to the backlog; the optional reason
    is stored (redacted) in the status event."""
    from ..guardrails import redact_secrets

    reason = redact_secrets((payload.reason if payload else None) or "").strip()
    reason = reason or "not stated"
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        if story.status != StoryStatus.PROPOSED:
            raise HTTPException(
                status_code=409,
                detail=f"only proposed stories can be released (story is {story.status})",
            )
        story.status = StoryStatus.BACKLOG
        return _commit_and_publish(
            db,
            story,
            "status",
            with_actor_role(
                {"from": StoryStatus.PROPOSED, "to": story.status,
                 "released": True, "reason": reason},
                request,
            ),
        )


@router.post(
    "/{story_id}/proposal/decline",
    response_model=StoryOut,
    dependencies=[Depends(require_human("decline proposal", "ask the owner"))],
)
def decline_proposal(
    story_id: str, payload: ProposalDeclineBody, request: Request
) -> StoryOut:
    """Owner declines a parked proposal: it moves to superseded and the
    redacted reason is stored as a story note."""
    from ..guardrails import redact_secrets

    reason = redact_secrets(payload.reason).strip()
    if not reason:
        raise HTTPException(status_code=400, detail="reason is empty after redaction")
    body = f"Declined: {reason}"
    if len(body.encode("utf-8")) > 8192:
        raise HTTPException(
            status_code=400,
            detail="reason exceeds 8192 bytes (counted after secret redaction)",
        )
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        if story.status != StoryStatus.PROPOSED:
            raise HTTPException(
                status_code=409,
                detail=f"only proposed stories can be declined (story is {story.status})",
            )
        _refuse_live_dependents(db, story.id)
        db.add(StoryNote(story_id=story.id, body=body, author="owner"))
        finish.set_final(db, story, StoryStatus.SUPERSEDED)
        return _commit_and_publish(
            db,
            story,
            "status",
            with_actor_role(
                {"from": StoryStatus.PROPOSED, "to": story.status,
                 "declined": True, "reason": reason},
                request,
            ),
        )


@router.post("/{story_id}/merge_into", response_model=StoryOut)
def merge_into_story(story_id: str, payload: MergeIntoBody, request: Request) -> StoryOut:
    """Coordinator folds an unrefined story into an existing story: its content
    becomes a note on the target and it moves to superseded."""
    from ..guardrails import redact_secrets

    target_id = payload.target.strip()
    with session_scope(request.app.state.engine) as db:
        source = _get_story(db, story_id)
        _triage_guard(db, source, payload.by)
        _refuse_live_dependents(db, source.id)
        if target_id == story_id:
            raise HTTPException(status_code=409, detail="cannot merge a story into itself")
        target = db.get(Story, target_id)
        if target is None:
            raise HTTPException(status_code=404, detail=f"target story {target_id} not found")
        if target.status in (StoryStatus.UNREFINED, StoryStatus.DONE, StoryStatus.SUPERSEDED):
            raise HTTPException(
                status_code=409, detail=f"cannot merge into a {target.status} story"
            )
        body = redact_secrets(
            f"Merged from {source.id} (filed_by: {source.filed_by or 'unknown'})\n\n"
            f"Title:\n{source.title or '(none)'}\n\n"
            f"Description:\n{source.description or '(none)'}\n\n"
            f"Acceptance:\n{source.acceptance or '(none)'}"
        )
        body = body.encode("utf-8")[:8192].decode("utf-8", errors="ignore")
        reason = f"merged into {target.id}"
        db.add(StoryNote(story_id=target.id, body=body, author=payload.by))
        db.add(StoryNote(story_id=source.id, body=f"Merged into {target.id}", author=payload.by))
        finish.set_final(db, source, StoryStatus.SUPERSEDED)
        out = _commit_and_publish(
            db,
            source,
            "status",
            {"from": StoryStatus.UNREFINED, "to": source.status,
             "merged_into": target.id, "reason": reason, "by": payload.by},
        )
        record_event(
            db,
            target.id,
            "note",
            {"merged_from": source.id, "by": payload.by, "feedback": False},
        )
        return out


def cancel_superseded_pickup(story_runner, story_id: str) -> None:
    if not story_runner.is_running(story_id):
        return
    # a silent pickup may still hold the story; its stage guards make late
    # writes no-ops, so a failed or timed-out cancel is not fatal
    try:
        anyio.from_thread.run(story_runner.cancel, story_id)
    except Exception as e:
        log.debug("cancelling pickup of superseded story %s failed: %s", story_id, e)


def discard_superseded_worktree(engine, project_root: str | None, story_id: str) -> None:
    """Best-effort; unmerged code without a discard record is kept."""
    if not project_root:
        return
    try:
        discards.remove(engine, story_id, project_root)
    except workspaces.WorkspaceError as e:
        log.debug("discarding worktree for superseded story %s failed: %s", story_id, e)


def pr_config_snapshot(row: Project | None) -> SimpleNamespace | None:
    """Snapshot the PR config as a detached value object: the ORM row
    expires on commit (expire_on_commit), so every pr_* read after
    session_scope closes raised DetachedInstanceError — a Gitea outage
    then 500s the supersede instead of being recorded as the
    best-effort PR failure it is meant to be. Call inside the session."""
    return (
        SimpleNamespace(
            pr_api_base=row.pr_api_base,
            pr_repo=row.pr_repo,
            pr_token_file=row.pr_token_file,
            forge=row.forge,
        )
        if row and all((row.pr_api_base, row.pr_repo, row.pr_token_file))
        else None
    )


def close_superseded_pr(project, pr_index: int, body: str) -> str | None:
    """Best-effort PR teardown for a superseded story: comment, then close.
    Returns the error string on a PullRequestError, None on success. Never
    fatal: DB truth must not hinge on Gitea (an already-merged PR 409s on
    close)."""
    from ..forge import forge_for

    try:
        token = forge_errors.read_token(project.pr_token_file)
        forge_for(project).create_pull_comment(
            project.pr_api_base, project.pr_repo, token, int(pr_index), body=body
        )
        forge_for(project).close_pull(
            project.pr_api_base, project.pr_repo, token, int(pr_index)
        )
    except forge_errors.PullRequestError as e:
        return str(e)
    return None


@router.post("/{story_id}/supersede", response_model=StoryOut)
def supersede_story(story_id: str, request: Request, payload: SupersedeBody) -> StoryOut:
    """Close a FAILED, HUMAN_REVIEW, BACKLOG, QUEUED, BLOCKED or UNREFINED story as
    superseded: its work was made irrelevant by another one (a duplicate, a
    hand-landed fix, an abandoned direction, a decision made without code).

    Terminal like `done` — the story leaves its lane and is excluded from
    runner pickup and every retry set, so the failed lane holds only
    actionable failures. `superseded_by` names the story id (or a free-text
    note) that made the work irrelevant; the event trail records both it and
    the operator that closed the story.

    A story that live stories (not done/superseded) still list in their
    `depends_on` is refused with 409 naming them: re-point their depends_on
    or supersede them first. Nothing is written then.

    In every allowed status the worktree and branch are removed. Unmerged code
    goes into a discard record first, and only a human or the project
    coordinator may do that (403; 409 when the diff cannot be saved).
    Superseding at the human gate also comments and closes an open pull
    request best-effort: a failure there is recorded in the note event, never
    fatal. Superseding a queued story also cancels a pickup
    still in flight. Still-running stories (in_progress, ai_review,
    executing, landing) are refused with 409: cancel/kill them first, they
    belong to the runner or the land poller. done and superseded are already
    terminal."""
    from ..guardrails import redact_secrets

    reason = redact_secrets(payload.reason).strip()
    if not reason:
        raise HTTPException(status_code=400, detail="reason is empty after redaction")
    note_body = f"Superseded: {reason}"
    if len(note_body.encode("utf-8")) > 8192:
        raise HTTPException(
            status_code=400,
            detail="reason exceeds 8192 bytes (counted after secret redaction)",
        )
    engine = request.app.state.engine

    def check(db: Session) -> Story:
        story = _get_story(db, story_id)
        refuse_agent_on_cycle(db, story, request)
        open_cycle = db.exec(
            select(ReviewCycle).where(
                ReviewCycle.review_story_id == story.id, ReviewCycle.status == "open"
            )
        ).first()
        if open_cycle is not None:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"story is the review story of open review cycle {open_cycle.id}; "
                    f"abandon the cycle instead: POST /api/v1/projects/"
                    f"{open_cycle.project_id}/review-cycles/{open_cycle.id}/abandon "
                    f"(MCP tool abandon_review_cycle)"
                ),
            )
        if story.status in (
            StoryStatus.LANDING,
            StoryStatus.IN_PROGRESS,
            StoryStatus.AI_REVIEW,
            StoryStatus.EXECUTING,
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"story is still running ({story.status}) — cancel the "
                    f"story first if its work was superseded"
                ),
            )
        if story.status not in (
            StoryStatus.FAILED,
            StoryStatus.HUMAN_REVIEW,
            StoryStatus.BACKLOG,
            StoryStatus.QUEUED,
            StoryStatus.UNREFINED,
            StoryStatus.BLOCKED,
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"only failed, human-review, backlog, queued, blocked or "
                    f"unrefined stories can be superseded (story is {story.status})"
                ),
            )
        live_dependents = [s.id for s in unblock.live_dependents(db, {story_id})]
        if live_dependents:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"story has live dependents: {', '.join(live_dependents)}; "
                    f"re-point their depends_on or supersede them first"
                ),
            )
        return story

    with Session(engine) as db:
        check(db)
    discards.record(
        engine, story_id, action="supersede", request=request,
        by=payload.by, reason=reason, replaced_by=payload.superseded_by,
    )  # fmt: skip
    with session_scope(engine) as db:
        story = check(db)
        project_id = story.project_id
        at_gate = story.status == StoryStatus.HUMAN_REVIEW
        row = db.get(Project, story.project_id) if story.project_id else None
        project = pr_config_snapshot(row)
        pr_index = story.pr_index
        prev = story.status
        finish.set_final(db, story, StoryStatus.SUPERSEDED)
        story.error = None
        story.land_state = None
        db.add(StoryNote(story_id=story.id, body=note_body, author=payload.by))
        out = _commit_and_publish(
            db,
            story,
            "status",
            with_actor_role(
                {
                    "from": prev,
                    "to": story.status,
                    "superseded": True,
                    "superseded_by": payload.superseded_by or None,
                    "reason": reason,
                    "by": payload.by,
                },
                request,
            ),
        )
        record_event(
            db,
            story.id,
            "note",
            {
                "superseded": True,
                "superseded_by": payload.superseded_by or None,
                "reason": reason,
                "by": payload.by,
                "feedback": False,
            },
        )

    if prev == StoryStatus.QUEUED:
        cancel_superseded_pickup(request.app.state.story_runner, story_id)

    # best-effort teardown outside the story transaction (same deal as
    # re-spec): a failure here must not roll back the transition
    discard_superseded_worktree(engine, story_project_root(engine, project_id), story_id)

    if not at_gate:
        # only the gate holds an open PR
        return out

    pr_error: str | None = None
    if pr_index is not None and project and all(
        (project.pr_api_base, project.pr_repo, project.pr_token_file)
    ):
        pr_error = close_superseded_pr(
            project,
            pr_index,
            (
                f"Superseded{f' by {payload.superseded_by}' if payload.superseded_by else ''}"
                f"{f' by {payload.by}' if payload.by else ''} — closing without merging. "
                f"Reason: {reason}"
            ),
        )

    if pr_error is not None or pr_index is not None:
        with session_scope(request.app.state.engine) as db:
            record_event(
                db,
                story_id,
                "note",
                {
                    "superseded": True,
                    "superseded_by": payload.superseded_by or None,
                    "reason": reason,
                    "by": payload.by,
                    "feedback": False,
                    "pr_index": pr_index,
                    "pr_closed": pr_error is None,
                    **({"pr_error": pr_error} if pr_error else {}),
                },
            )
    return out


@router.post(
    "/{story_id}/re-spec",
    response_model=StoryOut,
    summary="Discard the spec and queue the story for a fresh spec run",
)
def respec_story(story_id: str, request: Request, payload: ReSpecBody | None = None) -> StoryOut:
    """Throw the generated spec away and start the pipeline from spec
    generation: spec/base_ref/claim cleared, spec_version back to 0 (the next
    generated spec becomes v1 again), status queued.

    The worktree of an internal story is discarded best-effort: a stale one
    would otherwise re-pin `base_ref` onto the old coder commits and show
    already-merged work as this run's diff. Old spec events stay in the
    history (the event log is append-only); only the current spec is dropped.

    Accepts failed, blocked, backlog or queued. Unlike /retry, it refuses a
    parked story ("failed with unmerged work: ...") with 409."""
    payload = payload or ReSpecBody()
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        if story.status == StoryStatus.PROPOSED:
            raise HTTPException(status_code=409, detail=PROPOSAL_DETAIL)
        if story.status not in RETRYABLE_STATUSES:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"only failed, backlog or queued stories can be re-specced "
                    f"(story is {story.status})"
                ),
            )
        prev = story.status
        execution = story.execution or StoryExecution.INTERNAL
        project_id = story.project_id

    # best-effort worktree teardown outside the story transaction: a failure
    # here must not roll back the transition
    engine = request.app.state.engine
    project_root = story_project_root(engine, project_id)
    if execution == StoryExecution.INTERNAL and project_root:
        discards.record(
            engine, story_id, action="re-spec", request=request,
            by=payload.by, reason=payload.reason, replaced_by=payload.replaced_by,
        )  # fmt: skip
        try:
            if not discards.remove(engine, story_id, project_root):
                raise HTTPException(status_code=409, detail=CODE_CHANGED_DETAIL)
        except workspaces.WorkspaceError as e:
            # recorded, never fatal: the re-pinned base_ref guard in
            # _execute_story already handles a missing/rebuilt worktree
            log.debug("discarding worktree for re-specced story %s failed: %s", story_id, e)

    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        story.spec = None
        story.spec_version = 0
        story.spec_rejects = 0  # the reject loop restarts with the spec
        story.spec_history = None
        story.base_ref = None
        finish.clear_approval(story)
        # hygiene: base_ref restarts from scratch, so the code-gate reject
        # marker must not survive into the next execution round (step 6b)
        story.code_reject_head = None
        story.error = None
        story.queued_at = utcnow()
        story.status = StoryStatus.QUEUED
        out = _commit_and_publish(
            db, story, "status", {"from": prev, "to": story.status, "re_spec": True}
        )
        record_event(
            db,
            story.id,
            "note",
            {"reason": "re-spec by operator", "by": payload.by, "feedback": False},
        )
        return out


@router.post(
    "/{story_id}/veto",
    response_model=StoryOut,
    dependencies=[Depends(require_human("veto story", "ask the owner"))],
)
async def veto_story(story_id: str, payload: VetoBody, request: Request) -> StoryOut:
    """Owner vetoes a tier-2 story that is not done: any in-flight run is
    cancelled first, then the story moves to proposed as tier 3 with the
    redacted reason stored as a note."""
    from ..guardrails import redact_secrets

    reason = redact_secrets(payload.reason).strip()
    if not reason:
        raise HTTPException(status_code=400, detail="reason is empty after redaction")
    body = f"Vetoed: {reason}"
    if len(body.encode("utf-8")) > 8192:
        raise HTTPException(
            status_code=400,
            detail="reason exceeds 8192 bytes (counted after secret redaction)",
        )
    in_flight = {StoryStatus.IN_PROGRESS, StoryStatus.AI_REVIEW, StoryStatus.EXECUTING}
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        if story.tier != 2:
            raise HTTPException(
                status_code=409,
                detail=f"only tier 2 stories can be vetoed (story is tier {story.tier})",
            )
        if story.status == StoryStatus.DONE:
            raise HTTPException(status_code=409, detail="a done story cannot be vetoed")
        was_in_flight = story.status in in_flight
    if was_in_flight:
        # a veto must stop the work: the dead task cannot overwrite the new status
        await request.app.state.story_runner.cancel(story_id)
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        if story.tier != 2 or story.status == StoryStatus.DONE:
            raise HTTPException(status_code=409, detail="story changed during veto")
        old_status = story.status
        db.add(StoryNote(story_id=story.id, body=body, author="owner"))
        story.tier = 3
        story.tier_reason = f"vetoed: {reason}"
        story.status = StoryStatus.PROPOSED
        return _commit_and_publish(
            db,
            story,
            "status",
            with_actor_role(
                {"from": old_status, "to": story.status, "vetoed": True, "reason": reason},
                request,
            ),
        )


@router.post("/{story_id}/cancel", response_model=StoryOut)
async def cancel_story(
    story_id: str, request: Request, payload: CancelBody | None = None
) -> StoryOut:
    """Abort an in-flight run: the runner's asyncio task is cancelled, the
    partial worktree is PRESERVED — uncommitted changes are committed as
    "wip: cancelled" onto fubala/<story_id> and pushed — and the story lands in
    failed with error "cancelled by <by>". A story with unmerged work is never
    failed: it parks in human_review with "failed with unmerged work: cancelled
    by <by>". /discard (or delete) remains
    the only removal path. Unresolved conflicts skip the wip commit (recorded
    as a note) so markers are never committed as a resolution.

    Allowed from in_progress/executing/ai_review — the statuses an operator
    can plausibly want to interrupt. Orphans (in flight before a restart, no
    task handle) cancel as a pure DB transition."""
    cancellable = {
        StoryStatus.IN_PROGRESS,
        StoryStatus.EXECUTING,
        StoryStatus.AI_REVIEW,
    }
    payload = payload or CancelBody()
    project_root_global = load_settings(request.app.state.engine).get("project_root")
    with session_scope(request.app.state.engine) as db:
        story = _get_story(db, story_id)
        refuse_agent_on_cycle(db, story, request)
        if story.status not in cancellable:
            raise HTTPException(
                status_code=409,
                detail=(
                    "only in-flight stories can be cancelled "
                    f"(story is {story.status})"
                ),
            )
        base_ref = story.base_ref
        story_project_root = None
        if story.project_id:
            project = db.get(Project, story.project_id)
            story_project_root = project.root if project is not None else None

    await cancel_inflight_story(
        request, story_id, payload.by, base_ref, story_project_root, project_root_global
    )
    return _fetch_story_out(request, story_id)


async def cancel_inflight_story(
    request: Request,
    story_id: str,
    by: str,
    base_ref: str | None,
    story_project_root: str | None,
    project_root_global: str | None,
) -> None:
    """The part of cancel_story after its guards: runner cancel, _fail, the
    cancelled note and the wip commit."""
    # abort the pipeline first: once the task is dead it cannot race the
    # transition below (its own status guards make late writes no-ops anyway)
    await request.app.state.story_runner.cancel(story_id)

    # reuses _fail: keeps the dependent cascade + event/publish semantics
    request.app.state.story_runner._fail(story_id, f"cancelled by {by}")
    with session_scope(request.app.state.engine) as db:
        record_event(
            db,
            story_id,
            "note",
            with_actor_role({"cancelled": True, "by": by, "feedback": False}, request),
        )

    # preserve the partial worktree as a wip commit on the story
    # branch (the branch keeps `base_ref` so /retry and /discard keep
    # working, and the work survives for inspection or landing).
    # The worktree can exist WITHOUT a pinned base_ref yet: the story polls
    # "executing + worktree exists" while workspaces.create() is still in
    # flight, and the runner commits base_ref only in the session AFTER it
    # returns. A cancel landing in that window must still be handled here —
    # or the scratch checkout outlives the story (test_cancel_aborts_inflight_
    # coder_run). Resolve the worktree's own project root first — for a
    # story whose project root differs from the global setting, the global
    # root resolves to the wrong repo and the worktree ops silently no-op.
    if base_ref or workspaces.worktree_exists(story_project_root or project_root_global, story_id):
        project_root = story_project_root or project_root_global
        if project_root:
            try:
                unresolved = workspaces.unmerged(project_root, story_id)
                if unresolved:
                    # `git add -A` inside commit() would stage conflict
                    # markers as if they were a resolution — never commit
                    # through a conflicted tree; surface it instead
                    with session_scope(request.app.state.engine) as db:
                        record_event(
                            db,
                            story_id,
                            "note",
                            {
                                "wip": "skipped — unresolved conflicts",
                                "paths": unresolved[:10],
                            },
                        )
                else:
                    workspaces.commit(project_root, story_id, "wip: cancelled")
            except workspaces.WorkspaceError as e:
                with session_scope(request.app.state.engine) as db:
                    record_event(
                        db,
                        story_id,
                        "note",
                        {"worktree": "wip commit failed after cancel", "error": str(e)},
                    )
                log.warning("wip commit after cancel failed for %s: %s", story_id, e)
    await request.app.state.story_runner._push_round(story_id)


def _fetch_story_out(request: Request, story_id: str) -> StoryOut:
    with session_scope(request.app.state.engine) as db:
        return _effective_out(db, _get_story(db, story_id))
