"""Epics: the grouping layer above stories."""

from __future__ import annotations

import asyncio
import json
from datetime import date
from typing import Literal

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, func
from sqlmodel import Session, col, select

from .. import finish, train, unblock, workspaces
from ..auth import caller_role, require_human, require_human_or_coordinator, with_actor_role
from ..db import session_scope
from ..epic_tasks import open_tasks, open_tasks_detail
from ..maintenance_epic import get_or_create_maintenance_epic
from ..models import (
    Epic,
    EpicEvent,
    EpicProject,
    Project,
    ProjectDelivery,
    Repo,
    Story,
    StoryNote,
    StoryStatus,
    TrainBatch,
    TrainBatchState,
    effective_active_limit,
    utcnow,
)
from ..my_work import may_drop_ask, unfinished_owner_ask
from ..runner import record_event
from ..schemas import (
    AskFulfil,
    DropAsk,
    StoryCreate,
    apply_ask_fields,
    as_utc_iso,
    one_line_or_400,
)
from ..settings_store import load_settings
from ..target_branch import epic_has_started_story, validate_target_branch
from .stories import (
    _resolve_project_ref,
    cancel_inflight_story,
    cancel_superseded_pickup,
    close_superseded_pr,
    create_story,
    discard_superseded_worktree,
    pr_config_snapshot,
    story_project_root,
)

router = APIRouter(prefix="/epics", tags=["epics"])

SCOPE_FIELDS = ("goal", "in_scope", "out_of_scope", "done_criterion")
# scope growth is human-only; every refusal points at the proposal flow
HINT = "file a proposal: create_story with proposal {grows, why, unlocks}"


def _log(db: Session, epic_id: str, kind: str, data: dict, request: Request) -> None:
    db.add(
        EpicEvent(epic_id=epic_id, kind=kind, data=json.dumps(with_actor_role(data, request)))
    )


class EpicCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=20_000)
    goal: str = Field(default="", max_length=20_000)
    in_scope: str = Field(default="", max_length=20_000)
    out_of_scope: str = Field(default="", max_length=20_000)
    done_criterion: str = Field(default="", max_length=20_000)
    target_branch: str | None = None
    verify_command: str | None = Field(default=None, max_length=2000)
    asked_by: str | None = None
    asked_at: date | None = None
    asked_words: str | None = None
    done_when: str | None = None
    projects: list[str] | None = None


class EpicUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    status: str | None = Field(default=None, pattern="^(open|done|archived)$")
    goal: str | None = Field(default=None, max_length=20_000)
    in_scope: str | None = Field(default=None, max_length=20_000)
    out_of_scope: str | None = Field(default=None, max_length=20_000)
    done_criterion: str | None = Field(default=None, max_length=20_000)
    target_branch: str | None = None
    verify_command: str | None = Field(default=None, max_length=2000)
    asked_by: str | None = None
    asked_at: date | None = None
    asked_words: str | None = None
    done_when: str | None = None
    projects: list[str] | None = None


def _resolve_projects(db: Session, refs: list[str] | None) -> list[str]:
    """Project refs (ids, prefixes, names) to unique ids; one project is the default."""
    if refs is None:
        found = db.exec(select(Project)).all()
        if len(found) == 1:
            return [found[0].id]
        listing = "; ".join(f"{p.name} ({p.id})" for p in found) or "none"
        raise HTTPException(
            status_code=422,
            detail=f"projects is required when there is not exactly one project: {listing}",
        )
    if not refs:
        raise HTTPException(status_code=422, detail="projects needs at least one project")
    return list(dict.fromkeys(_resolve_project_ref(db, r) for r in refs))


def _append_link(db: Session, epic_id: str, project_id: str) -> None:
    """Link the epic to the project at that project's last rank + 1."""
    exists = db.exec(
        select(EpicProject).where(
            EpicProject.epic_id == epic_id, EpicProject.project_id == project_id
        )
    ).first()
    if exists is not None:
        return
    top = db.exec(
        select(func.max(EpicProject.rank)).where(EpicProject.project_id == project_id)
    ).one()
    db.add(EpicProject(epic_id=epic_id, project_id=project_id, rank=(top or 0) + 1))
    db.flush()


def epic_out(db: Session, epic: Epic) -> dict:
    stories = db.exec(select(Story).where(Story.epic_id == epic.id)).all()
    links = db.exec(
        select(EpicProject).where(EpicProject.epic_id == epic.id).order_by(EpicProject.project_id)
    ).all()
    return {
        "id": epic.id,
        "title": epic.title,
        "description": epic.description,
        "status": epic.status,
        "goal": epic.goal,
        "in_scope": epic.in_scope,
        "out_of_scope": epic.out_of_scope,
        "done_criterion": epic.done_criterion,
        "target_branch": epic.target_branch,
        "verify_command": epic.verify_command,
        "asked_by": epic.asked_by,
        "asked_at": epic.asked_at.isoformat() if epic.asked_at else None,
        "asked_words": epic.asked_words,
        "done_when": epic.done_when,
        "fulfilled_at": as_utc_iso(epic.fulfilled_at) if epic.fulfilled_at else None,
        "fulfilled_note": epic.fulfilled_note,
        "ask_dropped_at": as_utc_iso(epic.ask_dropped_at) if epic.ask_dropped_at else None,
        "ask_dropped_reason": epic.ask_dropped_reason,
        "state": epic.state,
        "is_maintenance": epic.is_maintenance,
        "projects": [
            {
                "project_id": link.project_id,
                "rank": link.rank,
                "story_count": sum(1 for s in stories if s.project_id == link.project_id),
                "done_count": sum(
                    1
                    for s in stories
                    if s.project_id == link.project_id and s.status == StoryStatus.DONE
                ),
            }
            for link in links
        ],
        "story_count": len(stories),
        "done_count": sum(1 for s in stories if s.status == StoryStatus.DONE),
        "waiting_count": sum(1 for s in stories if s.status == StoryStatus.WAITING),
    }


@router.get("")
def list_epics(request: Request) -> list[dict]:
    with session_scope(request.app.state.engine) as db:
        epics = db.exec(select(Epic).order_by(Epic.updated_at.desc())).all()
        return [epic_out(db, e) for e in epics]


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_human("create epic", HINT))],
)
def create_epic(payload: EpicCreate, request: Request) -> dict:
    with session_scope(request.app.state.engine) as db:
        project_ids = _resolve_projects(db, payload.projects)
        fields = {f: getattr(payload, f) for f in ("title", "description", *SCOPE_FIELDS)}
        if payload.target_branch is not None:
            try:
                fields["target_branch"] = validate_target_branch(
                    db, payload.target_branch, None
                )
            except ValueError as e:
                raise HTTPException(status_code=422, detail=str(e)) from e
        if payload.verify_command is not None:
            fields["verify_command"] = payload.verify_command.strip() or None
        epic = Epic(**fields, state="planned")
        fields.update(apply_ask_fields(epic, payload))
        db.add(epic)
        db.flush()
        for project_id in project_ids:
            _append_link(db, epic.id, project_id)
        _log(db, epic.id, "created", {**fields, "projects": project_ids}, request)
        return epic_out(db, epic)


def _active_epics(db: Session, project_id: str, exclude_epic_id: str) -> tuple[int, list[Epic]]:
    project = db.get(Project, project_id)
    limit = effective_active_limit(project)
    epics = db.exec(
        select(Epic)
        .join(EpicProject, EpicProject.epic_id == Epic.id)
        .where(
            EpicProject.project_id == project_id,
            Epic.id != exclude_epic_id,
            Epic.state == "active",
            Epic.status == "open",
            col(Epic.is_maintenance).is_(False),
        )
        .order_by(Epic.title)
    ).all()
    return limit, list(epics)


class EpicStateBody(BaseModel):
    by: str | None = None


def _switch_state(
    db: Session, epic_id: str, target: str, request: Request, by: str | None = None
) -> dict:
    epic = db.get(Epic, epic_id)
    if epic is None:
        raise HTTPException(status_code=404, detail="epic not found")
    coordinators = []
    for link in db.exec(select(EpicProject).where(EpicProject.epic_id == epic_id)).all():
        project = db.get(Project, link.project_id)
        coordinators.append(project.coordinator if project else "")
    require_human_or_coordinator(
        request, "activate epic" if target == "active" else "plan epic", by, coordinators
    )
    if epic.is_maintenance:
        raise HTTPException(
            status_code=409, detail="maintenance epic is always active: its state cannot change"
        )
    if epic.status != "open":
        raise HTTPException(
            status_code=409, detail=f"epic is {epic.status}: only an open epic changes state"
        )
    if epic.state == target:
        return epic_out(db, epic)
    if target == "active":
        for link in db.exec(select(EpicProject).where(EpicProject.epic_id == epic_id)).all():
            limit, active = _active_epics(db, link.project_id, epic_id)
            if len(active) >= limit:
                project = db.get(Project, link.project_id)
                name = project.name if project else link.project_id
                listed = ", ".join(f"{e.title} ({e.id})" for e in active)
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"project {name} is at its limit of {limit} active epics: {listed}. "
                        "Close or plan one first."
                    ),
                )
    epic.state = target
    epic.updated_at = utcnow()
    db.add(epic)
    _log(db, epic.id, "activated" if target == "active" else "planned",
        {"by": by} if by else {},
        request,
    )
    db.flush()
    return epic_out(db, epic)


@router.post("/{epic_id}/activate")
def activate_epic(
    epic_id: str, request: Request, payload: EpicStateBody | None = None
) -> dict:
    with session_scope(request.app.state.engine) as db:
        return _switch_state(db, epic_id, "active", request, payload.by if payload else None)


def _refuse_writable_extras(db: Session, project: Project) -> None:
    """Raise 409 when the project has writable extra repos (unsupported on prototype branches)."""
    extra_ids = json.loads(project.extra_repo_ids or "[]")
    extras = db.exec(select(Repo).where(Repo.id.in_(extra_ids))).all() if extra_ids else []
    writable = [r.name for r in extras if r.write_allowed]
    if writable:
        raise HTTPException(
            status_code=409,
            detail=(
                "prototype branches do not support writable extra repos "
                f"({', '.join(writable)})"
            ),
        )


class SyncMainBody(BaseModel):
    project: str | None = None
    on_conflict: Literal["fail", "story"] = "fail"
    by: str | None = None


@router.post("/{epic_id}/sync-main", dependencies=[Depends(require_human("sync epic main", HINT))])
async def sync_epic_main(
    epic_id: str, request: Request, payload: SyncMainBody | None = None
) -> dict:
    """Merge the default tip into the epic's prototype branch (root repo only).

    A conflict is aborted (branch unchanged) and answered with 409; no story is
    filed. With `on_conflict="story"` a conflict instead files one code story in
    the epic (filed_by `by`) that merges the default branch into the target
    branch and resolves the conflicts, and answers 200 `conflict_story`; while
    that story is open a repeat call returns it with `existing: true`. See
    `workspaces.sync_main_into_target` for the concurrency caveat."""
    engine = request.app.state.engine
    with session_scope(engine) as db:
        epic = db.get(Epic, epic_id)
        if epic is None:
            raise HTTPException(status_code=404, detail="epic not found")
        target = epic.target_branch
        epic_title = epic.title
        if not target:
            raise HTTPException(status_code=409, detail="epic has no target branch")
        links = db.exec(select(EpicProject).where(EpicProject.epic_id == epic_id)).all()
        if not links:
            raise HTTPException(status_code=409, detail="epic has no linked project")
        if len(links) > 1:
            if payload is None or not payload.project:
                raise HTTPException(
                    status_code=400,
                    detail='epic has several projects: pass {"project": <id or name>}',
                )
            wanted = _resolve_project_ref(db, payload.project)
            if wanted not in {link.project_id for link in links}:
                raise HTTPException(status_code=400, detail="project is not linked to the epic")
            project_id = wanted
        else:
            project_id = links[0].project_id
        project = db.get(Project, project_id)
        if project is None:
            raise HTTPException(status_code=409, detail="linked project not found")
        _refuse_writable_extras(db, project)
        delivery = project.delivery or ProjectDelivery.MERGE
        primary = db.get(Repo, project.primary_repo_id) if project.primary_repo_id else None
        if primary is not None:
            db.expunge(primary)
    root = story_project_root(engine, project_id)
    if not root:
        raise HTTPException(status_code=409, detail="project has no root")
    try:
        status_, sha, conflicts = await asyncio.to_thread(
            workspaces.sync_main_into_target,
            root,
            target,
            delivery=delivery,
            repo_row=primary,
        )
    except workspaces.WorkspaceError as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    if status_ == "conflict":
        default_sha = status_.default_sha
        with session_scope(engine) as db:
            _log(
                db,
                epic_id,
                "sync_main_conflict",
                {
                    "target_branch": target,
                    "files": conflicts,
                    "default_sha": default_sha,
                    "target_sha": sha,
                },
                request,
            )
        if payload is None or payload.on_conflict != "story":
            raise HTTPException(
                status_code=409,
                detail=f"merging main into {target} conflicts: {', '.join(conflicts)}",
            )
        result = {
            "status": "conflict_story",
            "target_branch": target,
            "sha": sha,
            "default_sha": default_sha,
            "files": conflicts,
        }
        with session_scope(engine) as db:
            last = db.exec(
                select(EpicEvent)
                .where(EpicEvent.epic_id == epic_id, EpicEvent.kind == "sync_main_story_filed")
                .order_by(col(EpicEvent.id).desc())
            ).first()
            prev_id = json.loads(last.data or "{}").get("story_id") if last else None
            prev = db.get(Story, prev_id) if prev_id else None
            if prev is not None and prev.status not in (StoryStatus.DONE, StoryStatus.SUPERSEDED):
                return {**result, "story_id": prev.id, "existing": True}
        description = "\n".join(
            [
                f"Merge the default branch into the target branch of epic {epic_id}: {epic_title}",
                "",
                f"Target branch: {target} (head {sha})",
                f"Default branch head: {default_sha}",
                "",
                "Conflicting files:",
                *[f"- {f}" for f in conflicts],
                "",
                "Merge the default head into this branch, resolve the conflicts (regenerate "
                "generated files with the repo's own tools), and let the verify command "
                "decide whether the resolution is correct.",
            ]
        )
        story = await anyio.to_thread.run_sync(
            create_story,
            StoryCreate(
                title=f"Merge main into {target}: resolve conflicts"[:200],
                description=description,
                project_id=project_id,
                epic_id=epic_id,
                status=StoryStatus.BACKLOG,
                filed_by=payload.by,
            ),
            request,
        )
        with session_scope(engine) as db:
            _log(
                db,
                epic_id,
                "sync_main_story_filed",
                {
                    "story_id": story.id,
                    "files": conflicts,
                    "default_sha": default_sha,
                    "target_sha": sha,
                },
                request,
            )
        return {**result, "story_id": story.id}
    data = {
        "status": str(status_),
        "target_branch": target,
        "sha": sha,
        "default_sha": status_.default_sha,
    }
    with session_scope(engine) as db:
        _log(db, epic_id, "sync_main", data, request)
    return {"status": data["status"], "target_branch": target, "sha": sha}


class PromoteBody(BaseModel):
    by: str = Field(min_length=1)
    project: str | None = None


@router.post("/{epic_id}/promote", dependencies=[Depends(require_human("promote epic", HINT))])
async def promote_epic(epic_id: str, payload: PromoteBody, request: Request) -> dict:
    """File one UNREFINED story in the project's default epic for the lead to
    refine: the prototype branch, its drift from the default branch and the
    epic's done stories. Nothing is merged and no PR is opened; the epic stays
    open until the story is done (then it closes and `<t>` is deleted)."""
    engine = request.app.state.engine
    with session_scope(engine) as db:
        epic = db.get(Epic, epic_id)
        if epic is None:
            raise HTTPException(status_code=404, detail="epic not found")
        target = epic.target_branch
        if not target:
            raise HTTPException(status_code=409, detail="epic has no target branch")
        epic_title = epic.title
        links = db.exec(select(EpicProject).where(EpicProject.epic_id == epic_id)).all()
        if not links:
            raise HTTPException(status_code=409, detail="epic has no linked project")
        if len(links) > 1:
            if not payload.project:
                raise HTTPException(
                    status_code=400,
                    detail='epic has several projects: pass {"project": <id or name>}',
                )
            wanted = _resolve_project_ref(db, payload.project)
            if wanted not in {link.project_id for link in links}:
                raise HTTPException(status_code=400, detail="project is not linked to the epic")
            project_id = wanted
        else:
            project_id = links[0].project_id
        project = db.get(Project, project_id)
        if project is None:
            raise HTTPException(status_code=409, detail="linked project not found")
        if not (project.coordinator or "").strip():
            raise HTTPException(
                status_code=409,
                detail="project has no coordinator: an unrefined story could not be refined",
            )
        _refuse_writable_extras(db, project)
        open_promote = db.exec(
            select(Story).where(
                Story.promote_of_epic == epic_id,
                Story.status.notin_([StoryStatus.DONE, StoryStatus.SUPERSEDED]),
            )
        ).first()
        if open_promote is not None:
            raise HTTPException(
                status_code=409,
                detail=f"a promote story is already open: {open_promote.id}",
            )
        done = [
            (s.id, s.title)
            for s in db.exec(
                select(Story).where(Story.epic_id == epic_id, Story.status == StoryStatus.DONE)
            ).all()
        ]
        delivery = project.delivery or ProjectDelivery.MERGE
        primary = db.get(Repo, project.primary_repo_id) if project.primary_repo_id else None
        if primary is not None:
            db.expunge(primary)
    root = story_project_root(engine, project_id)
    if not root:
        raise HTTPException(status_code=409, detail="project has no root")
    try:
        snap = await asyncio.to_thread(
            workspaces.promote_snapshot, root, target, delivery=delivery, repo_row=primary
        )
    except workspaces.WorkspaceError as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    description = "\n".join(
        [
            f"Promote prototype epic {epic_id}: {epic_title}",
            "",
            f"Target branch: {target} (head {snap['sha']})",
            f"Default branch head: {snap['default_sha']}",
            "",
            "Done stories in the epic:",
            *([f"- {sid}: {title}" for sid, title in done] or ["- (none)"]),
            "",
            f"Diff stat ({target} against the default branch):",
            snap["stat"] or "(no difference)",
            "",
            "Drift: default-branch commits since the branch point or last sync:",
            snap["drift"] or "(none)",
            "",
            "Files changed on both sides:",
            *([f"- {f}" for f in snap["both"]] or ["- (none)"]),
            "",
            "Snapshot at filing time: re-check the drift when refining. Decide what goes "
            "along and how to handle the drift (merge, cherry-pick or rebuild on the "
            "default branch). When this story is done, the epic closes and "
            f"{target} is deleted; declining it leaves both in place.",
        ]
    )
    story = await anyio.to_thread.run_sync(
        create_story,
        StoryCreate(
            title=f"Promote prototype epic: {epic_title}"[:200],
            description=description,
            project_id=project_id,
            status=StoryStatus.UNREFINED,
            filed_by=payload.by,
        ),
        request,
    )
    with session_scope(engine) as db:
        row = db.get(Story, story.id)
        row.promote_of_epic = epic_id
        db.add(row)
        _log(
            db,
            epic_id,
            "promote_filed",
            {
                "story_id": story.id,
                "target_branch": target,
                "head_sha": snap["sha"],
                "by": payload.by,
            },
            request,
        )
    story.promote_of_epic = epic_id
    return story.model_dump(mode="json")


_INFLIGHT = (StoryStatus.IN_PROGRESS, StoryStatus.EXECUTING, StoryStatus.AI_REVIEW)


def _supersede_for_abandon(db: Session, story: Story, by: str, request: Request) -> None:
    prev = story.status
    finish.set_final(db, story, StoryStatus.SUPERSEDED)
    story.error = None
    story.land_state = None
    story.updated_at = utcnow()
    db.add(story)
    db.add(StoryNote(story_id=story.id, body="Superseded: prototype abandoned", author=by))
    record_event(
        db,
        story.id,
        "status",
        with_actor_role(
            {"from": prev, "to": story.status, "superseded": True, "reason": "prototype abandoned",
             "by": by},
            request,
        ),
    )


@router.post("/{epic_id}/abandon", dependencies=[Depends(require_human("abandon epic", HINT))])
async def abandon_epic(epic_id: str, request: Request) -> dict:
    """Abandon a prototype epic in one action: cancel and supersede its open
    stories, retire its target batches, delete `<t>`, record the deleted tip
    sha in an `abandoned` epic event and archive the epic (last, so a partial
    failure leaves the epic open and a retry finishes the job). A second call
    is a noop."""
    engine = request.app.state.engine
    by = f"abandon epic {epic_id}"
    with session_scope(engine) as db:
        epic = db.get(Epic, epic_id)
        if epic is None:
            raise HTTPException(status_code=404, detail="epic not found")
        target = epic.target_branch
        if not target:
            raise HTTPException(status_code=409, detail="epic has no target branch")
        if epic.is_maintenance:
            raise HTTPException(status_code=409, detail="the maintenance epic cannot be abandoned")
        if tasks := open_tasks(db, epic_id):
            raise HTTPException(status_code=409, detail=open_tasks_detail(tasks))
        if epic.status == "archived" and db.exec(
            select(EpicEvent.id).where(EpicEvent.epic_id == epic_id, EpicEvent.kind == "abandoned")
        ).first():
            return {"status": "noop", "epic_id": epic_id, "target_branch": target}
        links = db.exec(select(EpicProject).where(EpicProject.epic_id == epic_id)).all()
        projects: list[dict] = []
        for link in links:
            project = db.get(Project, link.project_id)
            if project is None:
                raise HTTPException(status_code=409, detail="linked project not found")
            _refuse_writable_extras(db, project)
            primary = db.get(Repo, project.primary_repo_id) if project.primary_repo_id else None
            if primary is not None:
                db.expunge(primary)
            projects.append(
                {
                    "id": project.id,
                    "delivery": project.delivery or ProjectDelivery.MERGE,
                    "repo": primary,
                }
            )
        stories = db.exec(select(Story).where(Story.epic_id == epic_id)).all()
        open_stories = [
            (s.id, s.status, s.base_ref, s.project_id)
            for s in stories
            if s.status not in (StoryStatus.DONE, StoryStatus.SUPERSEDED)
        ]
        # human_review stories hold a live PR: snapshot index and PR config
        # detached (the ORM rows expire on commit), as supersede_story does
        pr_info: dict[str, tuple[int, object | None]] = {}
        for s in stories:
            if s.status != StoryStatus.HUMAN_REVIEW or s.pr_index is None:
                continue
            row = db.get(Project, s.project_id) if s.project_id else None
            pr_info[s.id] = (
                s.pr_index,
                pr_config_snapshot(row),
            )
        epic_story_ids = {s.id for s in stories}
        dependents = [
            s.id for s in unblock.live_dependents(db, epic_story_ids, exclude=epic_story_ids)
        ]

    runner = request.app.state.story_runner
    global_root = load_settings(engine).get("project_root")
    touched: list[str] = []
    for sid, status_, base_ref, project_id in open_stories:
        if status_ == StoryStatus.LANDING:
            continue  # retired with its batch below
        root = story_project_root(engine, project_id) if project_id else None
        if status_ in _INFLIGHT:
            await cancel_inflight_story(request, sid, by, base_ref, root, global_root)
        with session_scope(engine) as db:
            story = db.get(Story, sid)
            if story is None or story.status in (StoryStatus.DONE, StoryStatus.SUPERSEDED):
                continue
            _supersede_for_abandon(db, story, by, request)
        touched.append(sid)
        if sid in pr_info and pr_info[sid][1] is not None:
            pr_index, pr_cfg = pr_info[sid]
            pr_error = await anyio.to_thread.run_sync(
                close_superseded_pr,
                pr_cfg,
                pr_index,
                f"Superseded by abandon epic {epic_id}: prototype abandoned — "
                "closing without merging.",
            )
            with session_scope(engine) as db:
                record_event(
                    db,
                    sid,
                    "note",
                    {"superseded": True, "pr_closed": pr_error is None, "pr_error": pr_error},
                )
        if status_ not in _INFLIGHT:
            if status_ == StoryStatus.QUEUED:
                await anyio.to_thread.run_sync(cancel_superseded_pickup, runner, sid)
            await anyio.to_thread.run_sync(discard_superseded_worktree, engine, root, sid)

    def retire_all() -> None:
        for info in projects:
            with session_scope(engine) as db:
                project = db.get(Project, info["id"])
                if project is None:
                    continue
                train.retire_target_batches(db, project, target)
        with session_scope(engine) as db:
            for sid, status_, _, _ in open_stories:
                story = db.get(Story, sid)
                if status_ != StoryStatus.LANDING or story is None:
                    continue
                if story.status == StoryStatus.LANDING:
                    # never joined a batch; a MERGED batch's member is left alone
                    bid = story.train_batch_id
                    batch = db.get(TrainBatch, bid) if bid else None
                    if batch is not None and batch.state == TrainBatchState.MERGED:
                        continue
                    _supersede_for_abandon(db, story, by, request)
                if story.status == StoryStatus.SUPERSEDED:
                    touched.append(sid)

    await anyio.to_thread.run_sync(retire_all)

    deleted: list[dict] = []
    seen_roots: set[str] = set()
    for info in projects:
        root = story_project_root(engine, info["id"])
        if not root or root in seen_roots:
            continue
        seen_roots.add(root)
        try:
            tip = await anyio.to_thread.run_sync(
                lambda root=root, info=info: workspaces.delete_target_branch(
                    root, target, delivery=info["delivery"], repo_row=info["repo"]
                )
            )
        except workspaces.WorkspaceError as e:
            raise HTTPException(status_code=409, detail=str(e)) from None
        deleted.append({"project_id": info["id"], "tip_sha": tip})

    with session_scope(engine) as db:
        _log(
            db,
            epic_id,
            "abandoned",
            {
                "target_branch": target,
                "deleted": deleted,
                "stories": touched,
                "live_dependents": dependents,
            },
            request,
        )
        epic = db.get(Epic, epic_id)
        epic.status = "archived"
        epic.state = None
        epic.updated_at = utcnow()
        db.add(epic)
    return {
        "status": "abandoned",
        "epic_id": epic_id,
        "target_branch": target,
        "deleted": deleted,
        "stories": touched,
    }


@router.post("/{epic_id}/plan")
def plan_epic(epic_id: str, request: Request, payload: EpicStateBody | None = None) -> dict:
    with session_scope(request.app.state.engine) as db:
        return _switch_state(db, epic_id, "planned", request, payload.by if payload else None)


@router.patch("/{epic_id}")
def update_epic(epic_id: str, payload: EpicUpdate, request: Request) -> dict:
    with session_scope(request.app.state.engine) as db:
        epic = db.get(Epic, epic_id)
        if epic is None:
            raise HTTPException(status_code=404, detail="epic not found")
        if caller_role(request) == "agent":
            # the API cannot tell whether a scope change is wider, so every
            # scope change is human-only
            if any(getattr(payload, f) is not None for f in SCOPE_FIELDS):
                require_human("change epic scope", HINT)(request)
            if payload.status == "open" and epic.status in ("done", "archived"):
                require_human("reopen epic", HINT)(request)
        if epic.is_maintenance and payload.status in ("done", "archived"):
            raise HTTPException(
                status_code=409,
                detail=(
                    "maintenance epic cannot be closed: "
                    "it holds the project's epic-less stories"
                ),
            )
        if payload.status in ("done", "archived") and (tasks := open_tasks(db, epic_id)):
            raise HTTPException(status_code=409, detail=open_tasks_detail(tasks))
        if payload.status == "done":
            open_stories = db.exec(
                select(Story).where(
                    Story.epic_id == epic_id,
                    Story.status.notin_([StoryStatus.DONE, StoryStatus.SUPERSEDED]),
                )
            ).all()
            if open_stories:
                listed = ", ".join(f"{s.id} ({s.project_id})" for s in open_stories)
                raise HTTPException(
                    status_code=409,
                    detail=f"epic has open stories: {listed}",
                )
        removed: list[str] = []
        added: list[str] = []
        if payload.projects is not None:
            wanted = _resolve_projects(db, payload.projects)
            current = [
                link.project_id
                for link in db.exec(select(EpicProject).where(EpicProject.epic_id == epic_id))
            ]
            removed = [p for p in current if p not in wanted]
            added = [p for p in wanted if p not in current]
            if epic.is_maintenance and (removed or added):
                raise HTTPException(
                    status_code=409,
                    detail="maintenance epic is linked to its own project only",
                )
            for project_id in removed:
                count = db.exec(
                    select(func.count())
                    .select_from(Story)
                    .where(Story.epic_id == epic_id, Story.project_id == project_id)
                ).one()
                if count:
                    project = db.get(Project, project_id)
                    name = project.name if project else project_id
                    raise HTTPException(
                        status_code=409,
                        detail=f"project {name} still has {count} stories in this epic",
                    )
        changed: dict = {}
        was_closed = epic.status in ("done", "archived")
        for field in ("title", "description", "status", *SCOPE_FIELDS):
            value = getattr(payload, field)
            if value is not None:
                setattr(epic, field, value)
                changed[field] = value
        if "verify_command" in payload.model_fields_set:
            new_command = (payload.verify_command or "").strip() or None
            if new_command != epic.verify_command:
                epic.verify_command = new_command
                changed["verify_command"] = new_command
        if payload.status in ("done", "archived"):
            epic.state = None
            changed["state"] = None
        elif payload.status == "open" and was_closed:
            epic.state = "planned"
            changed["state"] = "planned"
        if "target_branch" in payload.model_fields_set:
            new_target = payload.target_branch
            if new_target is not None:
                try:
                    new_target = validate_target_branch(db, new_target, epic.id)
                except ValueError as e:
                    raise HTTPException(status_code=422, detail=str(e)) from e
            if new_target != epic.target_branch:
                if epic_has_started_story(db, epic.id):
                    raise HTTPException(
                        status_code=409,
                        detail="target_branch is locked: a story of this epic has started",
                    )
                epic.target_branch = new_target
                changed["target_branch"] = new_target
        changed.update(apply_ask_fields(epic, payload))
        if removed or added:
            db.exec(
                delete(EpicProject).where(
                    EpicProject.epic_id == epic_id, EpicProject.project_id.in_(removed)
                )
            )
            for project_id in added:
                _append_link(db, epic_id, project_id)
            changed["projects"] = {"added": added, "removed": removed}
        _log(db, epic.id, "updated", changed, request)
        epic.updated_at = utcnow()
        db.add(epic)
        db.flush()
        return epic_out(db, epic)


@router.post("/{epic_id}/fulfil_ask")
def fulfil_epic_ask(epic_id: str, payload: AskFulfil, request: Request) -> dict:
    with session_scope(request.app.state.engine) as db:
        epic = db.get(Epic, epic_id)
        if epic is None:
            raise HTTPException(status_code=404, detail="epic not found")
        note = one_line_or_400("note", payload.note, 300)
        if not epic.asked_by:
            raise HTTPException(status_code=400, detail="epic has no ask (asked_by is empty)")
        if state := unfinished_owner_ask(db, epic):
            raise HTTPException(status_code=409, detail=f"ask is not live: state is {state}")
        if epic.fulfilled_at is not None:
            raise HTTPException(status_code=409, detail="ask is already fulfilled")
        epic.fulfilled_at = utcnow()
        epic.fulfilled_note = note
        epic.updated_at = utcnow()
        db.add(epic)
        _log(db, epic.id, "updated", {"ask": "fulfilled", "note": note}, request)
        db.flush()
        return epic_out(db, epic)


@router.post("/{epic_id}/drop_ask")
def drop_epic_ask(epic_id: str, payload: DropAsk, request: Request) -> dict:
    with session_scope(request.app.state.engine) as db:
        epic = db.get(Epic, epic_id)
        if epic is None:
            raise HTTPException(status_code=404, detail="epic not found")
        reason = one_line_or_400("reason", payload.reason, 300)
        if not epic.asked_by:
            raise HTTPException(status_code=400, detail="epic has no ask (asked_by is empty)")
        linked = db.exec(
            select(EpicProject.project_id).where(EpicProject.epic_id == epic.id)
        ).all()
        if not may_drop_ask(db, payload.by, linked):
            raise HTTPException(
                status_code=403,
                detail="only a linked project's coordinator or the owner can drop an ask",
            )
        epic.ask_dropped_at = utcnow()
        epic.ask_dropped_reason = reason
        epic.updated_at = utcnow()
        db.add(epic)
        _log(db, epic.id, "updated", {"ask": "dropped", "reason": reason, "by": payload.by},
             request)
        db.flush()
        return epic_out(db, epic)


@router.delete("/{epic_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_epic(epic_id: str, request: Request) -> Response:
    with session_scope(request.app.state.engine) as db:
        epic = db.get(Epic, epic_id)
        if epic is None:
            raise HTTPException(status_code=404, detail="epic not found")
        if epic.is_maintenance:
            raise HTTPException(status_code=409, detail="maintenance epic cannot be deleted")
        for story in db.exec(select(Story).where(Story.epic_id == epic_id)).all():
            story.epic_id = (
                get_or_create_maintenance_epic(db.connection(), story.project_id)[0]
                if story.project_id
                else None
            )
            db.add(story)
        db.exec(delete(EpicProject).where(EpicProject.epic_id == epic_id))
        _log(db, epic_id, "deleted", {}, request)
        db.delete(epic)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
