"""Projects (workspaces) and live permission decisions."""

from __future__ import annotations

import json
import logging
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import load_only
from sqlmodel import Session, col, select

from .. import brief as brief_module
from .. import (
    finish,
    gate_decisions,
    live,
    mirrors,
    post_merge,
    review_cadence,
    review_methods,
    review_trigger,
)
from ..auth import (
    actor_fields,
    caller_role,
    require_human,
    require_human_or_coordinator,
    with_actor_role,
)
from ..db import session_scope
from ..events import bus
from ..guardrails import redact_secrets
from ..models import (
    SCOPE_VERDICTS,
    Epic,
    EpicEvent,
    EpicProject,
    PostMergeRun,
    Project,
    ProjectBriefVersion,
    ProjectDelivery,
    ProjectScopeVersion,
    Repo,
    ReviewCycle,
    Story,
    StoryEvent,
    StoryExecution,
    StoryGate,
    StoryNote,
    StoryStatus,
    TrainBatch,
    effective_active_limit,
    epic_counts_ready_to_close,
    utcnow,
)
from ..schemas import AbandonCycleBody, PostponeBody, as_utc_iso
from ..workspaces import WorkspaceError
from .epics import SCOPE_FIELDS
from .repos import _check_clone_url

log = logging.getLogger(__name__)

router = APIRouter(prefix="/projects", tags=["projects"])


class RegenRule(BaseModel):
    glob: str
    command: str

    @field_validator("glob", "command")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must not be empty")
        return v


REQUIRE_EPIC_DEPRECATION = "require_epic is ignored: every story gets an epic"


def _deprecations(payload) -> dict:
    if "require_epic" in payload.model_fields_set:
        return {"deprecations": [REQUIRE_EPIC_DEPRECATION]}
    return {}


def _regen_json(rules: list[RegenRule] | None) -> str:
    return json.dumps([r.model_dump() for r in rules or []])


def _regen_list(raw: str | None) -> list[dict]:
    try:
        data = json.loads(raw or "[]")
        return [{"glob": str(r["glob"]), "command": str(r["command"])} for r in data]
    except (ValueError, TypeError, KeyError):
        log.warning("regenerate_on_conflict is not valid JSON; reading as []")
        return []

# The merge train needs the same wiring the per-story PR needed: push delivery
# plus a complete pr_* set. Refused at project create/patch time (422) so the
# misconfiguration can never reach a story approval.
_TRAIN_WIRING_ERROR = (
    "merge train requires delivery=push and the full pr_* wiring "
    "(pr_api_base, pr_repo, pr_base_branch, pr_token_file)"
)


FORGES = ("gitea", "azure_devops", "github", "bitbucket")
# forge -> (display label, pr_repo shape; None = no pr_repo checks)
_FORGE_RULES: dict[str, tuple[str, str | None]] = {
    "azure_devops": ("Azure DevOps", "<project>/<repo>"),
    "bitbucket": ("Bitbucket", "<workspace>/<repo>"),
    "github": ("GitHub", None),
}


def _normalise_api_base(value: str | None) -> str | None:
    """Bare host base: callers append /api/v1/... themselves."""
    if not value:
        return None
    base = value.strip().rstrip("/")
    if base.lower().endswith("/api/v1"):
        base = base[: -len("/api/v1")]
    return base.rstrip("/") or None


def _train_ready(project: Project) -> bool:
    from .. import train as train_module

    return train_module.train_ready(project)


def _namespaces_json(values: list[str] | None) -> str | None:
    """Stripped, de-duplicated namespaces as JSON text (None when empty)."""
    clean = list(dict.fromkeys(v.strip() for v in values or [] if v and v.strip()))
    return json.dumps(clean) if clean else None


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    root: str = Field(min_length=1)
    extra_paths: list[str] = Field(default_factory=list)
    live_namespaces: list[str] | None = None
    live_grace_h: int = Field(default=24, ge=0)
    verify_command: str | None = None
    test_command: str | None = Field(
        default=None,
        description="Test command the coder may run via run_tests "
        "(empty = the tool is not exposed)",
    )
    post_merge_command: str | None = Field(
        default=None,
        description="Command run on the default branch after a land "
        "(null or blank = off; inert while merge_train is on)",
    )
    post_merge_on_red: str | None = Field(
        default=None,
        description='"alert" (default) or "pause_landing"',
    )
    # Checked in the handlers (400 on create and patch alike).
    executor: str = Field(
        default=StoryExecution.INTERNAL,
        description='"internal" = the server runner; "headless" = the Claude '
        "Code CLI runs the CODE stage",
    )

    delivery: str = Field(
        default=ProjectDelivery.MERGE,
        description='"merge" = merge the story branch into the root checkout; '
        '"push" = push the branch to the remote (optional Gitea PR)',
    )

    @field_validator("delivery")
    @classmethod
    def _delivery_must_be_known(cls, value: str) -> str:
        if value not in ProjectDelivery.ALL:
            raise ValueError(f"delivery must be one of {list(ProjectDelivery.ALL)}")
        return value

    pr_api_base: str | None = None
    pr_web_base: str | None = None
    pr_repo: str | None = None
    pr_base_branch: str | None = None
    pr_token_file: str | None = None
    # Checked in the handlers so a bad value gets 400, not 422.
    forge: str | None = None
    default_gate_spec: str | None = Field(
        default=None,
        description='Gate mode new stories start with at the SPEC gate ("human" | "auto")',
    )
    default_gate_code: str | None = Field(
        default=None,
        description='Gate mode new stories start with at the CODE gate ("human" | "auto")',
    )
    protected_globs: str | None = Field(
        default=None,
        max_length=2000,
        description="Comma-separated globs the auto code gate refuses to touch",
    )
    frozen_globs: str | None = Field(
        default=None,
        max_length=2000,
        description="Comma-separated globs no gate may ever touch",
    )
    regenerate_on_conflict: list[RegenRule] | None = Field(
        default=None,
        description="Land-conflict files matching a glob are regenerated by the command",
    )
    auto_max_diff_lines: int | None = Field(
        default=None,
        ge=0,
        description="Max added+removed diff lines an auto code gate may land (0 = no cap)",
    )
    merge_train: bool | None = Field(
        default=None,
        description="Batch gate-approved stories into one batch PR per window",
    )
    land_job: bool | None = Field(
        default=None,
        description="false = no CI land job; merge a green PR at once (Gitea only)",
    )
    train_window_s: int | None = Field(
        default=None,
        ge=1,
        description="Seconds a forming batch waits before flushing",
    )
    train_max: int | None = Field(
        default=None,
        ge=1,
        description="Members at which a forming batch flushes immediately",
    )
    weight: int | None = Field(
        default=None, ge=1, description="Fair-share weight (null = 1)"
    )
    max_slots: int | None = Field(
        default=None, ge=1, description="Cap on concurrent slots (null = no cap)"
    )
    active_limit: int | None = Field(
        default=None,
        ge=1,
        description="Human-only. Epics that may be active at once (null = 2)",
    )
    maintenance_rank: int | None = Field(
        default=None,
        ge=0,
        description="Human-only. Maintenance rank (null = 0)",
    )
    brief_token_budget: int | None = Field(
        default=None,
        ge=1,
        description="Approximate token budget for the project brief (default 8000)",
    )
    memory_in_prompts: bool | None = Field(
        default=None,
        description="Give the spec writer, coder and code reviewer the memory "
        "facts that fit their story (default off)",
    )
    brief_in_spec_prompt: bool | None = Field(
        default=None,
        description="Send the brief's Owner rules and Non-goals sections (plus "
        "the story's epic description) to the spec writer (default off)",
    )
    code_graph_enabled: bool | None = Field(
        default=None,
        description="code-review-graph: MCP server for CLI sessions and an "
        "impact report at every code review (default off)",
    )
    require_epic: bool | None = Field(
        default=None,
        description="Deprecated and ignored: every story gets an epic",
    )
    extra_repo_ids: list[str] | None = Field(
        default=None,
        description="Repo ids staged read-only for every story of the project",
    )
    repo_id: str | None = Field(
        default=None,
        description="Primary repo; a missing root is cloned from its mirror",
    )
    clone_url: str | None = Field(
        default=None,
        description="Primary repo by clone URL (registered on the fly when new); "
        "a missing root is cloned from its mirror",
    )

    @field_validator("default_gate_spec", "default_gate_code")
    @classmethod
    def _gate_must_be_known(cls, value: str | None) -> str | None:
        if value is not None and value not in StoryGate.ALL:
            raise ValueError(f"gate must be one of {list(StoryGate.ALL)}")
        return value

    @field_validator("post_merge_on_red")
    @classmethod
    def _on_red_must_be_known(cls, value: str | None) -> str | None:
        if value is not None and value not in ("alert", "pause_landing"):
            raise ValueError("post_merge_on_red must be one of ['alert', 'pause_landing']")
        return value

    @field_validator("clone_url")
    @classmethod
    def _clone_url(cls, value: str | None) -> str | None:
        return None if value is None else _check_clone_url(value)

    @model_validator(mode="after")
    def _one_repo(self) -> ProjectCreate:
        if self.repo_id is not None and self.clone_url is not None:
            raise ValueError("send repo_id or clone_url, not both")
        return self


class ProjectUpdate(BaseModel):
    name: str | None = None
    # Checked in the handler so a bad value gets 400, not 422; null/"" = gitea.
    forge: str | None = None
    root: str | None = None
    extra_paths: list[str] | None = None
    live_namespaces: list[str] | None = None
    live_grace_h: int | None = Field(default=None, ge=0)
    verify_command: str | None = None
    test_command: str | None = Field(
        default=None,
        description="Test command the coder may run via run_tests; an explicit "
        "null/empty clears it (the tool is then not exposed)",
    )
    post_merge_command: str | None = Field(
        default=None,
        description="Command run on the default branch after a land "
        "(null or blank = off; inert while merge_train is on)",
    )
    post_merge_on_red: str | None = Field(
        default=None,
        description='"alert" (default) or "pause_landing"',
    )
    enabled: bool | None = None
    review_every: int | None = Field(
        default=None,
        ge=0,
        description="Landed commits between reviews; an agent may only lower "
        "it to 1 or more, 0 (off) and raising it are human-only",
    )
    review_methods: dict | None = Field(
        default=None,
        description="Review methods, merged per method: {move_check: {enabled, "
        "min_block_lines}, static: {enabled}, complexity: {enabled, max_cc_growth, "
        "min_confidence}, security: {enabled, min_severity}, diff_coverage: {enabled, "
        "min_percent}}; turning a method off, lowering min_block_lines, min_severity "
        "or min_percent or raising max_cc_growth or "
        "min_confidence is human-only",
    )
    executor: str | None = Field(
        default=None,
        description="Default executor for the project's stories (read-time "
        "inheritance: existing stories are not rewritten)",
    )
    delivery: str | None = Field(
        default=None,
        description="merge (root checkout) or push (remote branch + optional PR)",
    )
    pr_api_base: str | None = None
    pr_web_base: str | None = None
    pr_repo: str | None = None
    pr_base_branch: str | None = None
    pr_token_file: str | None = None
    default_gate_spec: str | None = Field(
        default=None,
        description="Gate mode new stories start with at the SPEC gate "
        "(human | auto); explicit null/empty resets to human",
    )
    default_gate_code: str | None = Field(
        default=None,
        description="Gate mode new stories start with at the CODE gate "
        "(human | auto); explicit null/empty resets to human",
    )
    protected_globs: str | None = Field(
        default=None,
        max_length=2000,
        description="Comma-separated globs the auto code gate refuses to "
        "touch; explicit null/empty clears the list",
    )
    frozen_globs: str | None = Field(
        default=None,
        max_length=2000,
        description="Comma-separated globs no gate may ever touch; explicit "
        "null/empty clears the list",
    )
    regenerate_on_conflict: list[RegenRule] | None = Field(
        default=None,
        description="Land-conflict regenerate rules; explicit null/[] clears them",
    )
    auto_max_diff_lines: int | None = Field(
        default=None,
        ge=0,
        description="Max added+removed diff lines an auto code gate may "
        "land (0 = no cap); None = leave unchanged",
    )
    merge_train: bool | None = Field(
        default=None,
        description="Turn the merge train on/off; None = leave unchanged",
    )
    land_job: bool | None = Field(
        default=None,
        description="false = no CI land job; merge a green PR at once "
        "(Gitea only); None = leave unchanged",
    )
    train_window_s: int | None = Field(
        default=None,
        ge=1,
        description="Seconds a forming batch waits before flushing; "
        "None = leave unchanged",
    )
    train_max: int | None = Field(
        default=None,
        ge=1,
        description="Members at which a forming batch flushes immediately; "
        "None = leave unchanged",
    )
    weight: int | None = Field(
        default=None,
        ge=1,
        description="Fair-share weight; explicit null resets to 1",
    )
    max_slots: int | None = Field(
        default=None,
        ge=1,
        description="Cap on concurrent slots; explicit null removes the cap",
    )
    active_limit: int | None = Field(
        default=None,
        ge=1,
        description="Human-only. Epics that may be active at once; explicit null resets to 2",
    )
    maintenance_rank: int | None = Field(
        default=None,
        ge=0,
        description="Human-only. Maintenance rank; explicit null resets to 0",
    )
    brief_token_budget: int | None = Field(
        default=None,
        ge=1,
        description="Approximate token budget for the project brief; "
        "None = leave unchanged",
    )
    brief_in_spec_prompt: bool | None = Field(
        default=None,
        description="Send only the brief's Owner rules and Non-goals sections "
        "(plus the story's epic description) to the spec writer; "
        "None = leave unchanged",
    )
    memory_in_prompts: bool | None = Field(
        default=None,
        description="Memory facts in the spec, coder and code review prompts; "
        "None = leave unchanged",
    )
    code_graph_enabled: bool | None = Field(
        default=None,
        description="code-review-graph on or off for this project; "
        "None = leave unchanged",
    )
    require_epic: bool | None = Field(
        default=None,
        description="Deprecated and ignored: every story gets an epic",
    )
    extra_repo_ids: list[str] | None = Field(
        default=None,
        description="Repo ids staged read-only for every story; an explicit "
        "null or [] clears the list, an omitted key leaves it unchanged",
    )
    coordinator: str | None = Field(
        default=None,
        max_length=200,
        description="Who coordinates this project: free text naming an agent "
        "or session, never a token; explicit null/empty clears it",
    )

    @field_validator("review_methods")
    @classmethod
    def _review_methods_shape(cls, value: dict | None) -> dict | None:
        return value if value is None else review_methods.validate(value)

    @field_validator("default_gate_spec", "default_gate_code")
    @classmethod
    def _gate_must_be_known(cls, value: str | None) -> str | None:
        if value is not None and value not in StoryGate.ALL:
            raise ValueError(f"gate must be one of {list(StoryGate.ALL)}")
        return value

    @field_validator("post_merge_on_red")
    @classmethod
    def _on_red_must_be_known(cls, value: str | None) -> str | None:
        if value is not None and value not in ("alert", "pause_landing"):
            raise ValueError("post_merge_on_red must be one of ['alert', 'pause_landing']")
        return value


def _post_merge_out(db: Session, project_id: str) -> dict | None:
    run = db.exec(
        select(PostMergeRun)
        .where(PostMergeRun.project_id == project_id)
        .order_by(col(PostMergeRun.started_at).desc(), col(PostMergeRun.id).desc())
        .limit(1)
    ).first()
    if run is None:
        return None
    counts = dict(
        db.exec(
            select(Story.post_merge_state, func.count())
            .where(
                Story.project_id == project_id,
                col(Story.post_merge_state).in_(("pending", "red")),
            )
            .group_by(Story.post_merge_state)
        ).all()
    )
    return {
        "head_sha": run.head_sha,
        "status": run.status,
        "exit_code": run.exit_code,
        "started_at": as_utc_iso(run.started_at),
        "finished_at": as_utc_iso(run.finished_at) if run.finished_at else None,
        "output_tail": redact_secrets(run.output_tail) if run.output_tail else run.output_tail,
        "pending_stories": counts.get("pending", 0),
        "red_stories": counts.get("red", 0),
    }


def _project_out(db: Session, project: Project) -> dict:
    from ..runner import resolve_verify_command

    story_count = db.exec(
        select(func.count()).select_from(Story).where(Story.project_id == project.id)
    ).one()
    return {
        "id": project.id,
        "name": project.name,
        "root": project.root,
        "extra_paths": json.loads(project.extra_paths or "[]"),
        "live_namespaces": json.loads(project.live_namespaces or "[]"),
        "live_grace_h": project.live_grace_h,
        "verify_command": project.verify_command,
        "verify_command_set": bool(resolve_verify_command(db, project.id)[0]),
        "test_command": project.test_command,
        "post_merge_command": project.post_merge_command,
        "post_merge_on_red": project.post_merge_on_red or "alert",
        "post_merge_active": post_merge.is_active(project),
        "landing_paused": bool(project.landing_paused),
        "landing_pause_reason": project.landing_pause_reason,
        "landing_paused_at": project.landing_paused_at,
        "landing_pause_head": project.landing_pause_head,
        "post_merge": _post_merge_out(db, project.id),
        "live": live.project_live(db, project),
        "enabled": project.enabled,
        "review_every": project.review_every,
        "review_methods": review_methods.effective(project),
        "executor": project.executor or StoryExecution.INTERNAL,
        "delivery": project.delivery or ProjectDelivery.MERGE,
        "pr_api_base": project.pr_api_base,
        "pr_web_base": project.pr_web_base,
        "pr_repo": project.pr_repo,
        "pr_base_branch": project.pr_base_branch,
        "pr_token_file": project.pr_token_file,
        "forge": project.forge or "gitea",
        "default_gate_spec": project.default_gate_spec or StoryGate.HUMAN,
        "default_gate_code": project.default_gate_code or StoryGate.HUMAN,
        "protected_globs": project.protected_globs or "",
        "frozen_globs": project.frozen_globs or "",
        "regenerate_on_conflict": _regen_list(project.regenerate_on_conflict),
        "auto_max_diff_lines": project.auto_max_diff_lines
        if project.auto_max_diff_lines is not None
        else 400,
        "merge_train": bool(project.merge_train),
        "land_job": project.land_job is not False,
        "train_window_s": int(project.train_window_s or 300),
        "train_max": int(project.train_max or 6),
        "weight": int(project.weight or 1),
        "max_slots": project.max_slots,
        "active_limit": effective_active_limit(project),
        "maintenance_rank": (
            0 if project.maintenance_rank is None else project.maintenance_rank
        ),
        "train_paused": bool(project.train_paused),
        "train_paused_by": project.train_paused_by if project.train_paused else None,
        "train_pause_reason": (
            project.train_pause_reason if project.train_paused else None
        ),
        "train_paused_at": (
            as_utc_iso(project.train_paused_at)
            if project.train_paused and project.train_paused_at
            else None
        ),
        "brief_token_budget": brief_module.brief_budget(project),
        "brief_in_spec_prompt": bool(project.brief_in_spec_prompt),
        "memory_in_prompts": bool(project.memory_in_prompts),
        "code_graph_enabled": bool(project.code_graph_enabled),
        "extra_repo_ids": json.loads(project.extra_repo_ids or "[]"),
        "coordinator": project.coordinator,
        "scope": brief_module.scope_out(brief_module.current_scope(db, project.id)),
        "story_count": story_count,
        "root_exists": Path(project.root).exists(),
        "root_is_repo": (Path(project.root) / ".git").exists(),
    }


def _get_project(db: Session, project_id: str) -> Project:
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    return project


# Story status -> epic count bucket; None = excluded from total. A new
# StoryStatus without an entry fails the exhaustive mapping test.
EPIC_COUNT_BUCKET: dict[str, str | None] = {
    StoryStatus.DONE: "done",
    StoryStatus.QUEUED: "in_flight",
    StoryStatus.IN_PROGRESS: "in_flight",
    StoryStatus.AI_REVIEW: "in_flight",
    StoryStatus.HUMAN_REVIEW: "in_flight",
    StoryStatus.EXECUTING: "in_flight",
    StoryStatus.LANDING: "in_flight",
    StoryStatus.FAILED: "failed",
    StoryStatus.BLOCKED: "failed",
    StoryStatus.BACKLOG: "backlog",
    StoryStatus.UNREFINED: "backlog",
    StoryStatus.PROPOSED: "backlog",
    StoryStatus.WAITING: "backlog",
    StoryStatus.SUPERSEDED: None,
}


def _epic_rows(
    db: Session, project: Project
) -> tuple[list[tuple[Epic, int | None]], list[tuple[Epic, int | None]]]:
    """Open epics in queue order (with their link rank) and closed epics."""
    rows = db.exec(
        select(Epic, EpicProject.rank)
        .join(EpicProject, EpicProject.epic_id == Epic.id)
        .where(EpicProject.project_id == project.id)
    ).all()

    def eff(epic: Epic, rank: int | None) -> int | None:
        return (project.maintenance_rank or 0) if epic.is_maintenance else rank

    open_rows = [(e, eff(e, r)) for e, r in rows if e.status == "open"]
    open_rows.sort(
        key=lambda x: (
            x[1] is None,
            x[1] or 0,
            0 if x[0].is_maintenance else 1,
            x[0].created_at,
            x[0].id,
        )
    )
    closed = [(e, r) for e, r in rows if e.status != "open"]
    closed.sort(key=lambda x: x[0].updated_at, reverse=True)
    closed.sort(key=lambda x: x[0].status != "done")
    return open_rows, closed


def _project_epics_out(db: Session, project: Project) -> dict:
    open_rows, closed = _epic_rows(db, project)
    ranks = {e.id: r for e, r in open_rows + closed}
    epics = [e for e, _ in open_rows + closed]
    counts: dict[str, dict[str, int]] = {
        e.id: {"total": 0, "done": 0, "in_flight": 0, "backlog": 0, "failed": 0} for e in epics
    }
    if epics:
        grouped = db.exec(
            select(Story.epic_id, Story.status, func.count())
            .where(Story.project_id == project.id, col(Story.epic_id).in_([e.id for e in epics]))
            .group_by(Story.epic_id, Story.status)
        ).all()
        for epic_id, story_status, n in grouped:
            bucket = EPIC_COUNT_BUCKET.get(story_status)
            if bucket is None:
                continue
            counts[epic_id]["total"] += n
            counts[epic_id][bucket] += n
    candidates = [
        e for e, _ in open_rows if e.state == "active" and not e.is_maintenance
    ]
    ready: set[str] = set()
    if candidates:
        links: dict[str, set[str]] = {e.id: set() for e in candidates}
        for epic_id, project_id in db.exec(
            select(EpicProject.epic_id, EpicProject.project_id).where(
                col(EpicProject.epic_id).in_(list(links))
            )
        ).all():
            links[epic_id].add(project_id)
        tally: dict[str, dict[str, int]] = {e.id: {} for e in candidates}
        grouped_all = db.exec(
            select(Story.epic_id, Story.project_id, Story.status, func.count())
            .where(col(Story.epic_id).in_(list(links)))
            .group_by(Story.epic_id, Story.project_id, Story.status)
        ).all()
        for epic_id, story_project, story_status, n in grouped_all:
            if story_project not in links[epic_id] or EPIC_COUNT_BUCKET.get(story_status) is None:
                continue
            tally[epic_id][story_status] = tally[epic_id].get(story_status, 0) + n
        ready = {i for i, c in tally.items() if epic_counts_ready_to_close(c)}
    active_count = len(candidates)
    active_limit = effective_active_limit(project)
    next_planned = None
    if ready or active_count < active_limit:
        first = next(
            (e for e, _ in open_rows if e.state == "planned" and not e.is_maintenance), None
        )
        if first is not None:
            next_planned = {"id": first.id, "title": first.title}
    return {
        "active_limit": active_limit,
        "active_count": active_count,
        "next_planned": next_planned,
        "epics": [
            {
                "id": e.id,
                "title": e.title,
                "status": e.status,
                "state": e.state,
                "rank": ranks[e.id],
                "is_maintenance": e.is_maintenance,
                "counts": counts[e.id],
                "ready_to_close": e.id in ready,
            }
            for e in epics
        ],
    }


class EpicRankBody(BaseModel):
    rank: int = Field(ge=1)
    by: str | None = None


@router.get("/{project_id}/epics")
def list_project_epics(project_id: str, request: Request) -> dict:
    with session_scope(request.app.state.engine) as db:
        return _project_epics_out(db, _get_project(db, project_id))


@router.put("/{project_id}/epics/{epic_id}/rank")
def rank_epic(
    project_id: str, epic_id: str, payload: EpicRankBody, request: Request
) -> dict:
    with session_scope(request.app.state.engine) as db:
        project = _get_project(db, project_id)
        require_human_or_coordinator(request, "rank epic", payload.by, [project.coordinator])
        link = db.exec(
            select(EpicProject).where(
                EpicProject.project_id == project_id, EpicProject.epic_id == epic_id
            )
        ).first()
        epic = db.get(Epic, epic_id) if link else None
        if epic is None:
            raise HTTPException(status_code=404, detail="epic not linked to this project")
        if epic.is_maintenance:
            raise HTTPException(
                status_code=409, detail="maintenance epic is placed by maintenance_rank"
            )
        if epic.status != "open":
            raise HTTPException(
                status_code=409, detail=f"epic is {epic.status}: only open epics rank"
            )
        order = [e.id for e, _ in _epic_rows(db, project)[0] if not e.is_maintenance]
        order.remove(epic_id)
        order.insert(min(payload.rank, len(order) + 1) - 1, epic_id)
        links = {
            link.epic_id: link
            for link in db.exec(select(EpicProject).where(EpicProject.project_id == project_id))
        }
        for i, eid in enumerate(order, start=1):
            links[eid].rank = i
            db.add(links[eid])
        data = {"project_id": project_id, "rank": payload.rank}
        if payload.by:
            data["by"] = payload.by
        db.add(
            EpicEvent(
                epic_id=epic_id, kind="ranked", data=json.dumps(with_actor_role(data, request))
            )
        )
        db.flush()
        return _project_epics_out(db, project)


@router.get("")
def list_projects(request: Request) -> list[dict]:
    with session_scope(request.app.state.engine) as db:
        projects = db.exec(select(Project).order_by(Project.name)).all()
        return [_project_out(db, p) for p in projects]


class FsBrowseOut(BaseModel):
    path: str
    parent: str | None
    dirs: list[dict]
    home: str


@router.get("/fs/browse", response_model=FsBrowseOut)
def browse_folders(path: str | None = None) -> FsBrowseOut:
    """Directory browser for the zcode-style 'set a folder' pickers: lists
    subdirectories of a path (read-only metadata; hidden dirs are listed so
    nothing is unreachable, but symlink cycles are not followed)."""
    home = str(Path.home())
    target = str(Path(path).resolve()) if path else home
    target_path = Path(target)
    dirs: list[dict[str, str]] = []
    if not target_path.is_dir():
        raise HTTPException(status_code=400, detail=f"not a directory: {target}")
    try:
        for entry in sorted(target_path.iterdir(), key=lambda e: e.name.lower()):
            try:
                if entry.is_dir() and not entry.is_symlink():
                    dirs.append({"name": entry.name, "path": str(entry)})
            except OSError:
                continue
    except PermissionError:
        # unreadable directory: fall through to an empty listing; the UI
        # guides the user to type the path instead
        log.warning("fs browse: permission denied listing %s", target)
    return FsBrowseOut(
        path=target,
        parent=str(target_path.parent) if target_path.parent != target_path else None,
        dirs=dirs[:500],
        home=home,
    )


def _check_executor(value: str) -> None:
    if value not in StoryExecution.SETTABLE:
        raise HTTPException(
            status_code=400,
            detail=(
                f"executor must be one of {list(StoryExecution.SETTABLE)}; "
                "external execution was removed"
            ),
        )


def _check_forge(project_like) -> None:
    forge = project_like.forge
    if forge is not None and forge not in FORGES:
        raise HTTPException(status_code=400, detail=f"forge must be one of {list(FORGES)}")
    rules = _FORGE_RULES.get(forge)
    if rules is None:
        return
    label, shape = rules
    if shape is None:
        if project_like.merge_train:
            raise HTTPException(
                status_code=400, detail=f"merge-train is not supported for {label}"
            )
        return
    if project_like.delivery != ProjectDelivery.PUSH:
        raise HTTPException(
            status_code=400, detail=f"forge {forge} requires delivery=push"
        )
    for field in ("pr_api_base", "pr_repo", "pr_base_branch", "pr_token_file"):
        if not getattr(project_like, field):
            raise HTTPException(
                status_code=400,
                detail=f"forge {forge} requires {field} to be set",
            )
    parts = project_like.pr_repo.split("/")
    if len(parts) != 2 or not all(
        p and p == p.strip() and not any(c.isspace() for c in p) for p in parts
    ):
        raise HTTPException(
            status_code=400,
            detail=f"pr_repo must be exactly '{shape}' without whitespace",
        )
    if project_like.merge_train:
        raise HTTPException(
            status_code=400,
            detail=f"merge-train is not supported for {label}",
        )


@router.post("", status_code=status.HTTP_201_CREATED)
def create_project(payload: ProjectCreate, request: Request) -> dict:
    _check_executor(payload.executor)
    _check_forge(
        SimpleNamespace(
            forge=payload.forge or None,
            delivery=payload.delivery or ProjectDelivery.MERGE,
            pr_api_base=_normalise_api_base(payload.pr_api_base),
            pr_repo=payload.pr_repo or None,
            pr_base_branch=payload.pr_base_branch or None,
            pr_token_file=payload.pr_token_file or None,
            merge_train=bool(payload.merge_train),
        )
    )
    if payload.model_fields_set & {"active_limit", "maintenance_rank"}:
        require_human("set active_limit/maintenance_rank", "ask the owner")(request)
    root = str(Path(payload.root).resolve())
    engine = request.app.state.engine
    repo, new_repo = _resolve_repo(engine, payload, root)
    checkout_sha = None
    if repo is not None and not Path(root).exists():
        # outside any transaction: a slow clone must not block other writers
        try:
            checkout_sha = mirrors.checkout_root(repo, root, detect_branch=new_repo)
        except WorkspaceError as e:
            if new_repo:
                shutil.rmtree(mirrors.mirror_path(repo), ignore_errors=True)
            raise HTTPException(status_code=422, detail=str(e)) from None
    with session_scope(engine) as db:
        if new_repo:
            repo.name = _free_repo_name(db, repo.name)
            db.add(repo)
            db.flush()
        project = Project(
            name=payload.name,
            root=root,
            extra_paths=json.dumps([str(Path(p).resolve()) for p in payload.extra_paths]),
            live_namespaces=_namespaces_json(payload.live_namespaces),
            live_grace_h=payload.live_grace_h,
            verify_command=(payload.verify_command or None),
            test_command=(payload.test_command or None),
            post_merge_command=((payload.post_merge_command or "").strip() or None),
            post_merge_on_red=payload.post_merge_on_red,
            executor=payload.executor or StoryExecution.INTERNAL,
            delivery=payload.delivery or ProjectDelivery.MERGE,
            pr_api_base=_normalise_api_base(payload.pr_api_base),
            pr_web_base=(payload.pr_web_base or None),
            pr_repo=(payload.pr_repo or None),
            pr_base_branch=(payload.pr_base_branch or None),
            pr_token_file=(payload.pr_token_file or None),
            forge=payload.forge or None,
            default_gate_spec=payload.default_gate_spec or StoryGate.HUMAN,
            default_gate_code=payload.default_gate_code or StoryGate.HUMAN,
            protected_globs=payload.protected_globs or "",
            frozen_globs=payload.frozen_globs or "",
            regenerate_on_conflict=_regen_json(payload.regenerate_on_conflict),
            auto_max_diff_lines=(
                payload.auto_max_diff_lines
                if payload.auto_max_diff_lines is not None
                else 400
            ),
            merge_train=bool(payload.merge_train),
            land_job=payload.land_job is not False,
            train_window_s=(
                payload.train_window_s if payload.train_window_s is not None else 300
            ),
            train_max=payload.train_max if payload.train_max is not None else 6,
            weight=payload.weight,
            max_slots=payload.max_slots,
            active_limit=payload.active_limit,
            maintenance_rank=payload.maintenance_rank,
            brief_token_budget=(
                payload.brief_token_budget
                if payload.brief_token_budget is not None
                else brief_module.DEFAULT_BRIEF_TOKEN_BUDGET
            ),
            brief_in_spec_prompt=bool(payload.brief_in_spec_prompt),
            memory_in_prompts=payload.memory_in_prompts,
            code_graph_enabled=bool(payload.code_graph_enabled),
            extra_repo_ids=json.dumps(_checked_repo_ids(db, payload.extra_repo_ids)),
            primary_repo_id=repo.id if repo is not None else None,
        )
        db.add(project)
        db.flush()
        if project.merge_train and not _train_ready(project):
            raise HTTPException(
                status_code=422,
                detail=_TRAIN_WIRING_ERROR,
            )
        return {
            **_project_out(db, project),
            "checkout_sha": checkout_sha,
            **_deprecations(payload),
        }


def _free_repo_name(db: Session, base: str) -> str:
    """`base`, or `base-N` when taken (the primary-repo backfill rule)."""
    taken = set(db.exec(select(Repo.name)).all())
    name, n = base, 1
    while name in taken:
        n += 1
        name = f"{base}-{n}"
    return name


def _resolve_repo(engine, payload: ProjectCreate, root: str) -> tuple[Repo | None, bool]:
    """(repo, is_new): the row for repo_id / clone_url, or an unsaved new Repo."""
    if payload.repo_id is None and payload.clone_url is None:
        return None, False
    with session_scope(engine) as db:
        if payload.repo_id is not None:
            repo = db.get(Repo, payload.repo_id)
            if repo is None:
                raise HTTPException(
                    status_code=422, detail=f"unknown repo id: {payload.repo_id}"
                )
        else:
            repo = db.exec(select(Repo).where(Repo.clone_url == payload.clone_url)).first()
        if repo is not None:
            db.expunge(repo)
            return repo, False
        name = _free_repo_name(db, Path(root).name or "project")
    return Repo(name=name, clone_url=payload.clone_url, write_allowed=True), True


def _checked_repo_ids(db: Session, ids: list[str] | None) -> list[str]:
    """`ids` without duplicates (order kept); 422 naming any unknown repo id."""
    unique = list(dict.fromkeys(ids or []))
    unknown = [i for i in unique if db.get(Repo, i) is None]
    if unknown:
        raise HTTPException(
            status_code=422, detail=f"unknown repo id: {', '.join(unknown)}"
        )
    return unique


@router.patch("/{project_id}")
def update_project(project_id: str, payload: ProjectUpdate, request: Request) -> dict:
    """Partial update: omitted fields are left alone.

    brief_token_budget (>= 1) sets the brief's approximate token budget;
    brief_in_spec_prompt turns on sending ONLY the brief's Owner rules and
    Non-goals sections (plus the story's epic description) to the spec
    writer. The coder never receives the brief."""
    if payload.model_fields_set & {"active_limit", "maintenance_rank"}:
        require_human("set active_limit/maintenance_rank", "ask the owner")(request)
    with session_scope(request.app.state.engine) as db:
        if "coordinator" in payload.model_fields_set and caller_role(request) not in (
            "human",
            "legacy",
        ):
            raise HTTPException(
                status_code=403,
                detail="human-only action write project coordinator: agents are "
                "refused; propose the change as a tier-3 story",
            )
        project = _get_project(db, project_id)
        if payload.executor is not None:
            _check_executor(payload.executor)
        if payload.delivery is not None and payload.delivery not in ProjectDelivery.ALL:
            raise HTTPException(
                status_code=400,
                detail=f"delivery must be one of {list(ProjectDelivery.ALL)}",
            )
        if "forge" in payload.model_fields_set:
            if payload.forge and payload.forge not in FORGES:
                raise HTTPException(
                    status_code=400, detail=f"forge must be one of {list(FORGES)}"
                )
            project.forge = payload.forge or None
        if payload.root is not None:
            project.root = str(Path(payload.root).resolve())
        if payload.name is not None:
            project.name = payload.name
        if payload.extra_paths is not None:
            project.extra_paths = json.dumps(
                [str(Path(p).resolve()) for p in payload.extra_paths]
            )
        if payload.live_namespaces is not None:
            project.live_namespaces = _namespaces_json(payload.live_namespaces)
        if payload.live_grace_h is not None:
            project.live_grace_h = payload.live_grace_h
        if payload.verify_command is not None:
            project.verify_command = payload.verify_command or None
        if payload.test_command is not None:
            project.test_command = payload.test_command or None
        if "post_merge_command" in payload.model_fields_set:
            project.post_merge_command = (payload.post_merge_command or "").strip() or None
        if "post_merge_on_red" in payload.model_fields_set:
            project.post_merge_on_red = payload.post_merge_on_red
        if payload.enabled is not None:
            project.enabled = payload.enabled
        if payload.review_every is not None:
            new = payload.review_every
            if caller_role(request) == "agent" and not 1 <= new <= project.review_every:
                raise HTTPException(
                    status_code=403,
                    detail="human-only action review_every: agents are refused; "
                    "an agent may only lower it to 1 or more, ask a human to "
                    "turn it off or raise it",
                )
            if new > 0 and project.review_baseline_sha is None:
                project.review_baseline_sha = review_cadence.resolve_head(db, project)
            project.review_every = new
        if payload.review_methods is not None:
            methods = review_methods.effective(project)
            if caller_role(request) == "agent" and review_methods.loosens(
                methods, payload.review_methods
            ):
                require_human("loosen review_methods", "ask the owner")(request)
            for method, values in payload.review_methods.items():
                methods[method].update(values)
            try:
                review_methods.validate_merged(methods)
            except ValueError as error:
                raise HTTPException(status_code=422, detail=str(error)) from error
            project.review_methods = json.dumps(methods)
        # read-time inheritance: toggling the executor never rewrites the
        # project's stories — their NULL (inherit) rows resolve afresh on
        # every read, and explicit overrides are untouched.
        if payload.executor is not None:
            project.executor = payload.executor
        if payload.delivery is not None:
            project.delivery = payload.delivery
        # ---- auto-gate check inputs ----------------------------------
        # The gate defaults accept explicit null/"" (reset to human); the
        # glob lists and the diff cap follow the pr_* pattern instead —
        # model_fields_set distinguishes "clear it" from "leave it alone".
        for gate_field in ("default_gate_spec", "default_gate_code"):
            if gate_field in payload.model_fields_set:
                value = getattr(payload, gate_field)
                setattr(project, gate_field, value or StoryGate.HUMAN)
        for glob_field in ("protected_globs", "frozen_globs"):
            if glob_field in payload.model_fields_set:
                value = getattr(payload, glob_field)
                setattr(project, glob_field, value or "")
        if "regenerate_on_conflict" in payload.model_fields_set:
            project.regenerate_on_conflict = _regen_json(payload.regenerate_on_conflict)
        if "auto_max_diff_lines" in payload.model_fields_set:
            value = payload.auto_max_diff_lines
            project.auto_max_diff_lines = 400 if value is None else int(value)
        # ---- merge train ---------------------------------------------
        # train_ready is judged on the EFFECTIVE project after every field
        # in this PATCH has been applied, so the refusal catches a train
        # turned on without wiring AND wiring stripped from under a train.
        if "merge_train" in payload.model_fields_set:
            project.merge_train = bool(payload.merge_train)
        if "land_job" in payload.model_fields_set:
            project.land_job = payload.land_job is not False
        if "train_window_s" in payload.model_fields_set:
            project.train_window_s = (
                300 if payload.train_window_s is None else int(payload.train_window_s)
            )
        if "train_max" in payload.model_fields_set:
            project.train_max = 6 if payload.train_max is None else int(payload.train_max)
        if "weight" in payload.model_fields_set:
            project.weight = payload.weight
        if "max_slots" in payload.model_fields_set:
            project.max_slots = payload.max_slots
        if "active_limit" in payload.model_fields_set:
            project.active_limit = payload.active_limit
        if "maintenance_rank" in payload.model_fields_set:
            project.maintenance_rank = payload.maintenance_rank
        if payload.brief_token_budget is not None:
            project.brief_token_budget = int(payload.brief_token_budget)
        if payload.brief_in_spec_prompt is not None:
            project.brief_in_spec_prompt = payload.brief_in_spec_prompt
        if payload.memory_in_prompts is not None:
            project.memory_in_prompts = payload.memory_in_prompts
        if payload.code_graph_enabled is not None:
            project.code_graph_enabled = payload.code_graph_enabled
        if "extra_repo_ids" in payload.model_fields_set:
            project.extra_repo_ids = json.dumps(
                _checked_repo_ids(db, payload.extra_repo_ids)
            )
        if "coordinator" in payload.model_fields_set:
            project.coordinator = payload.coordinator or None
        # The pr_* fields are nullable, and PATCH must be able to actually
        # clear them: an explicit `null` in the body unsets the column (a
        # project dropping its Gitea wiring — landing stories are then parked
        # at the human gate by the poller), while an omitted key leaves the
        # stored value alone. `value is not None` cannot tell those apart, so
        # this loop keys off model_fields_set instead. `value or None` keeps
        # parity with create_project: "" also means "unset".
        for field in ("pr_api_base", "pr_web_base", "pr_repo", "pr_base_branch", "pr_token_file"):
            if field in payload.model_fields_set:
                value = getattr(payload, field)
                if field == "pr_api_base":
                    value = _normalise_api_base(value)
                setattr(project, field, value or None)
        _check_forge(project)
        # ---- merge train readiness ------------------------------------
        # Judged LAST, on the effective project after every field in this
        # PATCH has been applied: the refusal catches a train turned on
        # without wiring AND wiring stripped from under a running train.
        if bool(project.merge_train) and not _train_ready(project):
            raise HTTPException(status_code=422, detail=_TRAIN_WIRING_ERROR)
        project.updated_at = utcnow()
        db.add(project)
        db.flush()
        return {**_project_out(db, project), **_deprecations(payload)}


@router.get("/{project_id}/review-status")
def project_review_status(project_id: str, request: Request) -> dict:
    """Review cadence: commits landed since the baseline. Read-only."""
    with session_scope(request.app.state.engine) as db:
        project = _get_project(db, project_id)
        last = review_cadence.last_done_cycle(db, project_id)
        open_cycle = db.exec(
            select(ReviewCycle).where(
                ReviewCycle.project_id == project_id, ReviewCycle.status == "open"
            )
        ).first()
        counted = review_cadence.count_since(project, db)
        status_ = counted["status"]
        if project.review_every <= 0:
            status_ = "off"
        since = counted["commits_since"]
        return {
            "review_every": project.review_every,
            "status": status_,
            "last_cycle": _cycle_out(last),
            "commits_since": since,
            "review_commits_excluded": counted["review_commits_excluded"],
            "baseline_sha": counted["baseline_sha"],
            "note": counted["note"],
            "next_trigger_in": (
                max(project.review_every - since, 0)
                if status_ == "ok" and since is not None
                else None
            ),
            "open_cycle": _cycle_out(open_cycle),
            "open_cycle_holders": (
                review_trigger.cycle_holders(db, open_cycle) if open_cycle else []
            ),
        }


@router.get("/{project_id}/review-cycles")
def project_review_cycles(project_id: str, request: Request) -> list[dict]:
    """The project's review cycles, newest first. Read-only."""
    with session_scope(request.app.state.engine) as db:
        _get_project(db, project_id)
        cycles = db.exec(
            select(ReviewCycle)
            .where(ReviewCycle.project_id == project_id)
            .order_by(col(ReviewCycle.opened_at).desc())
        ).all()
        return [_cycle_out(c) for c in cycles]


# statuses in which the review story has a run; moving it would orphan the run
_REVIEW_MID_RUN = (
    StoryStatus.IN_PROGRESS,
    StoryStatus.EXECUTING,
    StoryStatus.AI_REVIEW,
    StoryStatus.LANDING,
)


@router.post(
    "/{project_id}/review-cycles/{cycle_id}/postpone",
    dependencies=[Depends(require_human("postpone review cycle", "ask the owner"))],
)
def postpone_review_cycle(
    project_id: str, cycle_id: str, payload: PostponeBody, request: Request
) -> dict:
    """Postpone an open review cycle (human only, once per cycle, with a
    reason): the review story moves to backlog and the soft freeze lifts
    until the commit count reaches 2 x `review_every`."""
    from ..runner import record_event, story_payload

    with session_scope(request.app.state.engine) as db:
        _get_project(db, project_id)
        cycle = db.get(ReviewCycle, cycle_id)
        if cycle is None or cycle.project_id != project_id:
            raise HTTPException(status_code=404, detail="review cycle not found")
        if cycle.status != "open":
            raise HTTPException(status_code=409, detail="review cycle is not open")
        if cycle.postponed_by is not None:
            raise HTTPException(
                status_code=409, detail="review cycle was already postponed once"
            )
        story = db.get(Story, cycle.review_story_id) if cycle.review_story_id else None
        if story is not None and story.status in _REVIEW_MID_RUN:
            raise HTTPException(
                status_code=409,
                detail=f"review story is mid-run ({story.status}); postpone it after the run",
            )
        cycle.postponed_at = utcnow()
        cycle.postponed_by = payload.by
        cycle.postpone_reason = payload.reason
        db.add(cycle)
        story_out = None
        if story is not None:
            prev = story.status
            story.status = StoryStatus.BACKLOG
            story.updated_at = utcnow()
            db.add(story)
            record_event(
                db,
                story.id,
                "status",
                with_actor_role(
                    {"from": prev, "to": story.status, "postponed": True, "by": payload.by},
                    request,
                ),
            )
            record_event(
                db,
                story.id,
                "note",
                with_actor_role(
                    {
                        "postponed": True,
                        "reason": payload.reason,
                        "by": payload.by,
                        "feedback": False,
                    },
                    request,
                ),
            )
        db.commit()
        if story is not None:
            story_out = story_payload(story)
        out = _cycle_out(cycle)
    if story_out is not None:
        bus.publish("story", {"story": story_out})
    return out


@router.post(
    "/{project_id}/review-cycles/{cycle_id}/abandon",
    dependencies=[Depends(require_human("abandon review cycle", "ask the owner"))],
)
def abandon_review_cycle(
    project_id: str, cycle_id: str, payload: AbandonCycleBody, request: Request
) -> dict:
    """Abandon an open review cycle (human only, with a reason): the cycle
    becomes `abandoned`, its review story and every live story in its
    dependent tree are superseded, and the next cycle starts again from this
    cycle's `from_sha`. A mid-run tree member gets 409 and nothing is
    written. Open pull requests of superseded stories are not closed."""
    from ..guardrails import redact_secrets
    from ..review_guard import dependent_tree
    from ..runner import record_event, story_payload
    from .stories import (
        cancel_superseded_pickup,
        discard_superseded_worktree,
        story_project_root,
    )

    reason = redact_secrets(payload.reason).strip()
    if not reason:
        raise HTTPException(status_code=400, detail="reason is empty after redaction")
    with session_scope(request.app.state.engine) as db:
        _get_project(db, project_id)
        cycle = db.get(ReviewCycle, cycle_id)
        if cycle is None or cycle.project_id != project_id:
            raise HTTPException(status_code=404, detail="review cycle not found")
        if cycle.status != "open":
            raise HTTPException(status_code=409, detail="review cycle is not open")
        members: list[Story] = []
        if cycle.review_story_id:
            stories = list(db.exec(select(Story).where(Story.project_id == project_id)).all())
            tree = dependent_tree(stories, cycle.review_story_id)
            members = [s for s in stories if s.id in tree]
        mid_run = sorted(s.id for s in members if s.status in _REVIEW_MID_RUN)
        if mid_run:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"review cycle stories are mid-run: {', '.join(mid_run)}; "
                    f"abandon the cycle after their runs"
                ),
            )
        cycle.status = "abandoned"
        cycle.completed_at = utcnow()
        db.add(cycle)
        changed: list[tuple[Story, str]] = []
        for story in members:
            if story.status in (StoryStatus.DONE, StoryStatus.SUPERSEDED):
                continue
            prev = story.status
            finish.set_final(db, story, StoryStatus.SUPERSEDED)
            story.error = None
            story.land_state = None
            story.updated_at = utcnow()
            db.add(story)
            db.add(
                StoryNote(
                    story_id=story.id,
                    body=f"Superseded: review cycle {cycle.id} abandoned: {reason}",
                    author=payload.by,
                )
            )
            record_event(
                db,
                story.id,
                "status",
                with_actor_role(
                    {
                        "from": prev,
                        "to": story.status,
                        "superseded": True,
                        "review_cycle": cycle.id,
                        "cycle_abandoned": True,
                        "reason": reason,
                        "by": payload.by,
                    },
                    request,
                ),
            )
            changed.append((story, prev))
        db.commit()
        story_outs = [(story_payload(story), story.id, prev) for story, prev in changed]
        out = _cycle_out(cycle)
    for story_out, _, _ in story_outs:
        bus.publish("story", {"story": story_out})
    # best-effort, as supersede_story does: a failure here must not undo the abandon
    project_root = story_project_root(request.app.state.engine, project_id)
    for _, story_id, prev in story_outs:
        if prev == StoryStatus.QUEUED:
            cancel_superseded_pickup(request.app.state.story_runner, story_id)
        if prev == StoryStatus.HUMAN_REVIEW:
            discard_superseded_worktree(request.app.state.engine, project_root, story_id)
    return out


def _cycle_out(c: ReviewCycle | None) -> dict | None:
    if c is None:
        return None
    return {
        "id": c.id,
        "from_sha": c.from_sha,
        "to_sha": c.to_sha,
        "review_story_id": c.review_story_id,
        "status": c.status,
        "postponed_at": as_utc_iso(c.postponed_at) if c.postponed_at else None,
        "postponed_by": c.postponed_by,
        "postpone_reason": c.postpone_reason,
        "opened_at": as_utc_iso(c.opened_at),
        "completed_at": as_utc_iso(c.completed_at) if c.completed_at else None,
    }


@router.get("/{project_id}/train")
def train_report_endpoint(
    project_id: str,
    request: Request,
    limit: int | None = Query(default=None, ge=1),
    contexts: bool = False,
) -> list[dict]:
    """The project's merge-train batches: state, member stories, batch PR.

    Read-only board data — the train panel renders this. Batches that only
    ever formed (a story rejected mid-window) report their members too, so
    the operator sees what was dropped and why. `contexts=true` adds the
    per-context CI state to every open batch (one Gitea read each: opt-in,
    the board polls this route every few seconds)."""
    from .. import train as train_module

    with session_scope(request.app.state.engine) as db:
        _get_project(db, project_id)
        return train_module.train_report(db, project_id, limit, contexts)


class _TrainBy(BaseModel):
    by: str

    @field_validator("by")
    @classmethod
    def _by_required(cls, value: str) -> str:
        value = " ".join((value or "").split())
        if not value:
            raise ValueError("by is required")
        return value


class TrainPauseBody(_TrainBy):
    reason: str

    @field_validator("reason")
    @classmethod
    def _reason_required(cls, value: str) -> str:
        value = (value or "").strip()
        if not value:
            raise ValueError("reason is required")
        return value


class TrainResumeBody(_TrainBy):
    reason: str | None = None


class TrainBounceBody(_TrainBy):
    story_id: str
    reason: str | None = None


class TrainForceMergeBody(TrainPauseBody):
    pass


class LandingResumeBody(TrainPauseBody):
    pass


def _train_op(request: Request, project_id: str, op, *args, as_project: bool = False):
    """Run one train operator function; TrainOpError becomes its HTTP status."""
    from .. import train as train_module

    with session_scope(request.app.state.engine) as db:
        project = _get_project(db, project_id)
        try:
            result = op(db, project, *args)
        except train_module.TrainOpError as e:
            raise HTTPException(status_code=e.status, detail=e.detail) from e
        if as_project:
            db.refresh(project)
            return _project_out(db, project)
        return result


@router.post("/{project_id}/train/pause")
def pause_train(project_id: str, payload: TrainPauseBody, request: Request) -> dict:
    """Stop forming batches from departing. Joining and judging go on."""
    from .. import train as train_module

    return _train_op(
        request, project_id, train_module.pause_train,
        payload.by, payload.reason, as_project=True,
    )


@router.post("/{project_id}/train/resume")
def resume_train(project_id: str, payload: TrainResumeBody, request: Request) -> dict:
    from .. import train as train_module

    return _train_op(
        request, project_id, train_module.resume_train,
        payload.by, (payload.reason or "").strip() or None, as_project=True,
    )


@router.post("/{project_id}/landing/resume")
def resume_landing(project_id: str, payload: LandingResumeBody, request: Request) -> dict:
    """Clear a post-merge landing pause without faking a green run."""
    from ..runner import record_event

    with session_scope(request.app.state.engine) as db:
        project = _get_project(db, project_id)
        if not project.landing_paused:
            raise HTTPException(status_code=409, detail="landing is not paused")
        post_merge.clear_landing_pause(project)
        db.add(project)
        for sid in db.exec(
            select(Story.id).where(Story.project_id == project_id, Story.status == "landing")
        ).all():
            record_event(
                db, sid, "note",
                {
                    "land_pause_cleared": True,
                    "by": payload.by,
                    "feedback": False,
                    "reason": payload.reason,
                },
            )
        db.flush()
        db.refresh(project)
        return _project_out(db, project)


@router.post("/{project_id}/train/batches/{batch_id}/rerun")
def rerun_train_batch(
    project_id: str, batch_id: str, payload: _TrainBy, request: Request
) -> dict:
    """Re-run CI on an open batch's unchanged head."""
    from .. import train as train_module

    return _train_op(
        request, project_id, train_module.rerun_batch, batch_id, payload.by
    )


@router.post("/{project_id}/train/batches/{batch_id}/bounce")
def bounce_train_member(
    project_id: str, batch_id: str, payload: TrainBounceBody, request: Request
) -> dict:
    """Send one member back to the human gate; the others re-form."""
    from .. import train as train_module

    return _train_op(
        request, project_id, train_module.bounce_member,
        batch_id, payload.story_id, payload.by,
        (payload.reason or "").strip() or None,
    )


@router.post("/{project_id}/train/batches/{batch_id}/land-now")
def land_train_batch_now(
    project_id: str, batch_id: str, payload: _TrainBy, request: Request
) -> dict:
    """Merge a green open batch PR now (409 when pending, red or touching the
    forge's CI paths, .gitea/ on Gitea)."""
    from .. import train as train_module

    return _train_op(
        request, project_id, train_module.land_batch_now, batch_id, payload.by
    )


@router.post("/{project_id}/train/batches/{batch_id}/force-merge")
def force_merge_train_batch(
    project_id: str, batch_id: str, payload: TrainForceMergeBody, request: Request
) -> dict:
    """Merge a green open batch PR even when it touches the forge's CI paths
    (.gitea/ on Gitea). By and reason
    are required and land on every member's note."""
    from .. import train as train_module

    return _train_op(
        request, project_id, train_module.force_merge_batch,
        batch_id, payload.by, payload.reason, actor_fields(request),
    )


@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_project(project_id: str, request: Request) -> Response:
    with session_scope(request.app.state.engine) as db:
        project = _get_project(db, project_id)
        for story in db.exec(
            select(Story).where(Story.project_id == project_id)
        ).all():
            story.project_id = None
            db.add(story)
        for row in db.exec(
            select(ProjectBriefVersion).where(
                ProjectBriefVersion.project_id == project_id
            )
        ).all():
            db.delete(row)
        for row in db.exec(
            select(ProjectScopeVersion).where(
                ProjectScopeVersion.project_id == project_id
            )
        ).all():
            db.delete(row)
        for batch in db.exec(
            select(TrainBatch).where(TrainBatch.project_id == project_id)
        ).all():
            db.delete(batch)
        db.flush()
        db.delete(project)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---- project brief -----------------------------------------------------------


class BriefWrite(BaseModel):
    body: str = Field(description="The full Markdown brief")
    base_version: int = Field(
        ge=0,
        description="The version this edit is based on (0 = no brief yet); "
        "a stale base is refused with 409",
    )
    author: str = Field(default="", max_length=200)


def _stale_brief(project: Project, db: Session) -> HTTPException:
    current = brief_module.brief_out(
        project, brief_module.current_brief(db, project.id)
    )
    return HTTPException(
        status_code=409,
        detail={
            "message": f"stale base_version: the current brief is v{current['version']}",
            "current": current,
        },
    )


@router.get("/{project_id}/brief")
def get_project_brief(
    project_id: str, request: Request, version: int | None = None
) -> dict:
    """The project's brief (current, or `?version=N`). An empty brief also
    carries `template`, the suggested eight-section skeleton."""
    with session_scope(request.app.state.engine) as db:
        project = _get_project(db, project_id)
        if version is None:
            row = brief_module.current_brief(db, project_id)
        else:
            row = brief_module.brief_version(db, project_id, version)
            if row is None:
                raise HTTPException(status_code=404, detail="brief version not found")
        out = brief_module.brief_out(project, row)
        out["scope"] = brief_module.scope_out(brief_module.current_scope(db, project_id))
        if not out["body"]:
            out["template"] = brief_module.BRIEF_TEMPLATE
        return out


@router.put("/{project_id}/brief")
def put_project_brief(project_id: str, payload: BriefWrite, request: Request) -> dict:
    """Save a new brief version. Concurrency rule: `base_version` must equal
    the current version, else 409 with `detail.current` (the brief as it is
    now); re-read, merge, and retry against that version. History is
    append-only: a restore is a PUT of the old body."""
    engine = request.app.state.engine
    try:
        with session_scope(engine) as db:
            project = _get_project(db, project_id)
            current = brief_module.current_brief(db, project_id)
            current_version = current.version if current is not None else 0
            if payload.base_version != current_version:
                raise _stale_brief(project, db)
            row = ProjectBriefVersion(
                project_id=project_id,
                version=current_version + 1,
                body=payload.body,
                author=payload.author,
            )
            db.add(row)
            db.flush()
            out = brief_module.brief_out(project, row)
    except IntegrityError:
        # a concurrent writer took the same version number first
        with session_scope(engine) as db:
            raise _stale_brief(_get_project(db, project_id), db) from None
    return out


@router.get("/{project_id}/brief/versions")
def list_project_brief_versions(project_id: str, request: Request) -> list[dict]:
    """The brief's versions, newest first: metadata and tokens, no bodies."""
    with session_scope(request.app.state.engine) as db:
        _get_project(db, project_id)
        rows = db.exec(
            select(ProjectBriefVersion)
            .where(ProjectBriefVersion.project_id == project_id)
            .order_by(ProjectBriefVersion.version.desc())
        ).all()
        return [
            {
                "version": r.version,
                "author": r.author,
                "created_at": as_utc_iso(r.created_at),
                "tokens": brief_module.approx_tokens(r.body),
            }
            for r in rows
        ]


# ---- project scope -----------------------------------------------------------


class ScopeWrite(BaseModel):
    in_scope: str = Field(default="", description="What this project is for")
    out_of_scope: str = Field(default="", description="Explicitly not in scope")
    boundaries: str = Field(
        default="", description="Repos, clusters, hosts and paths the work may touch"
    )
    base_version: int = Field(
        ge=0,
        description="The version this edit is based on (0 = no scope yet); "
        "a stale base is refused with 409",
    )
    author: str = Field(default="", max_length=200)


def _stale_scope(db: Session, project_id: str) -> HTTPException:
    current = brief_module.scope_out(brief_module.current_scope(db, project_id))
    return HTTPException(
        status_code=409,
        detail={
            "message": f"stale base_version: the current scope is v{current['version']}",
            "current": current,
        },
    )


# every story column the digest reads
_DIGEST_COLUMNS = (
    Story.id,
    Story.title,
    Story.status,
    Story.created_at,
    Story.epic_id,
    Story.tier,
    Story.tier_reason,
    Story.tier_decided_by,
    Story.filed_by,
    Story.created_by,
    Story.proposal_grows,
    Story.proposal_why,
    Story.proposal_unlocks,
    Story.scope_verdict,
    Story.scope_verdict_at,
)


def _digest_story(s: Story) -> dict:
    return {
        "id": s.id,
        "title": s.title,
        "status": str(s.status),
        "tier": s.tier,
        "tier_reason": s.tier_reason,
        "creator": s.filed_by or s.created_by,
        "tier_decided_by": s.tier_decided_by,
        "proposal_grows": s.proposal_grows,
        "proposal_why": s.proposal_why,
        "proposal_unlocks": (
            json.loads(s.proposal_unlocks) if s.proposal_unlocks is not None else None
        ),
        "created_at": as_utc_iso(s.created_at),
    }


def _digest_decisions(db: Session, by_id: dict[str, Story]) -> dict:
    """The gate decisions of the last 7 days, newest first, with their counts."""
    since = utcnow().replace(tzinfo=None) - timedelta(days=7)
    recent = select(StoryEvent.story_id).where(
        col(StoryEvent.story_id).in_(list(by_id)),
        col(StoryEvent.kind).in_(gate_decisions.SOURCE_KINDS),
        StoryEvent.created_at > since,
    )
    # a story's earlier events too: they say whether an event predates roles
    events: dict[str, list[StoryEvent]] = {}
    for ev in db.exec(
        select(StoryEvent)
        .where(
            col(StoryEvent.story_id).in_(recent),
            col(StoryEvent.kind).in_(gate_decisions.SOURCE_KINDS),
        )
        .order_by(StoryEvent.id)
    ):
        events.setdefault(ev.story_id, []).append(ev)
    cutoff = as_utc_iso(since)
    rows = sorted(
        (
            {"story_id": sid, "title": by_id[sid].title, **d}
            for sid, story_events in events.items()
            for d in gate_decisions.decisions(story_events)
            if datetime.fromisoformat(d["at"]) > datetime.fromisoformat(cutoff)
        ),
        key=lambda r: r["event_id"],
        reverse=True,
    )
    roles = dict.fromkeys(("human", "agent", "auto", "legacy", "not_recorded"), 0)
    for row in rows:
        roles[row["actor_role"] or "not_recorded"] += 1
    return {
        "since": cutoff,
        "roles": roles,
        "overrides": sum(r["override_verify"] for r in rows),
        "review_skipped": sum(r["review_skipped"] for r in rows),
        "decisions": rows,
    }


@router.get("/{project_id}/digest")
def get_project_digest(
    project_id: str, request: Request, since: str | None = None
) -> dict:
    """Stories added and tier moves since `since` (default: 24 h), plus every
    proposed story and the gate decisions of the last 7 days."""
    if since is None:
        since_dt = utcnow().replace(tzinfo=None) - timedelta(hours=24)
    else:
        try:
            since_dt = datetime.fromisoformat(since.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail="since is not an ISO 8601 timestamp"
            ) from exc
        if since_dt.tzinfo is not None:
            since_dt = since_dt.astimezone(UTC).replace(tzinfo=None)
    with session_scope(request.app.state.engine) as db:
        _get_project(db, project_id)
        stories = db.exec(
            select(Story)
            .where(Story.project_id == project_id)
            .options(load_only(*_DIGEST_COLUMNS, raiseload=True))
        ).all()
        by_id = {s.id: s for s in stories}
        new = sorted(
            (s for s in stories if s.created_at > since_dt),
            key=lambda s: s.created_at,
            reverse=True,
        )
        proposals = sorted(
            (s for s in stories if s.status == StoryStatus.PROPOSED),
            key=lambda s: s.created_at,
            reverse=True,
        )
        moves: list[dict] = []
        if by_id:
            events = db.exec(
                select(StoryEvent)
                .where(StoryEvent.story_id.in_(list(by_id)))
                .where(StoryEvent.created_at > since_dt)
                .where(StoryEvent.kind.in_(["tier", "status"]))
                .order_by(StoryEvent.created_at.desc(), StoryEvent.id.desc())
            ).all()
            for ev in events:
                try:
                    data = json.loads(ev.data or "{}")
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                if ev.kind == "tier":
                    frm, to = data.get("from"), data.get("to")
                elif data.get("vetoed") is True:
                    frm, to = 2, 3
                else:
                    continue
                moves.append(
                    {
                        "story_id": ev.story_id,
                        "title": by_id[ev.story_id].title,
                        "from": frm,
                        "to": to,
                        "reason": data.get("reason"),
                        "at": as_utc_iso(ev.created_at),
                    }
                )
        # epics have no project link: an epic counts for this project when
        # at least one of the project's stories is in it
        epic_ids = {s.epic_id for s in stories if s.epic_id}
        epic_writes: list[dict] = []
        if epic_ids:
            epic_events = db.exec(
                select(EpicEvent)
                .where(EpicEvent.epic_id.in_(list(epic_ids)))
                .where(EpicEvent.created_at > since_dt)
                .order_by(EpicEvent.created_at.desc(), EpicEvent.id.desc())
            ).all()
            for ev in epic_events:
                try:
                    data = json.loads(ev.data or "{}")
                except ValueError:
                    continue
                if not isinstance(data, dict) or data.get("actor_role") != "agent":
                    continue
                # a create logs every field; only the filled ones are writes
                fields = [
                    f
                    for f in (*SCOPE_FIELDS, "status")
                    if f in data and (ev.kind != "created" or data[f])
                ]
                if not fields:
                    continue
                epic = db.get(Epic, ev.epic_id)
                epic_writes.append(
                    {
                        "epic_id": ev.epic_id,
                        "title": epic.title if epic is not None else "deleted",
                        "kind": ev.kind,
                        "fields": fields,
                        "at": as_utc_iso(ev.created_at),
                    }
                )
        return {
            "since": as_utc_iso(since_dt),
            "stories": [_digest_story(s) for s in new],
            "tier_moves": moves,
            "epic_scope_writes": epic_writes,
            "scope_verdicts": {
                v: sum(
                    1
                    for s in stories
                    if s.scope_verdict == v
                    and s.scope_verdict_at is not None
                    and s.scope_verdict_at > since_dt
                )
                for v in SCOPE_VERDICTS
            },
            "proposals": [_digest_story(s) for s in proposals],
            "gate_decisions": _digest_decisions(db, by_id),
        }


@router.get("/{project_id}/scope")
def get_project_scope(
    project_id: str, request: Request, version: int | None = None
) -> dict:
    """The project's scope (current, or `?version=N`); empty at version 0."""
    with session_scope(request.app.state.engine) as db:
        _get_project(db, project_id)
        if version is None:
            row = brief_module.current_scope(db, project_id)
        else:
            row = db.exec(
                select(ProjectScopeVersion).where(
                    ProjectScopeVersion.project_id == project_id,
                    ProjectScopeVersion.version == version,
                )
            ).first()
            if row is None:
                raise HTTPException(status_code=404, detail="scope version not found")
        return brief_module.scope_out(row)


@router.put(
    "/{project_id}/scope",
    dependencies=[
        Depends(
            require_human(
                "write project scope", "propose the change as a tier-3 story"
            )
        )
    ],
)
def put_project_scope(project_id: str, payload: ScopeWrite, request: Request) -> dict:
    """Save a new scope version (human only). `base_version` must equal the
    current version, else 409 with `detail.current`."""
    engine = request.app.state.engine
    try:
        with session_scope(engine) as db:
            _get_project(db, project_id)
            current = brief_module.current_scope(db, project_id)
            current_version = current.version if current is not None else 0
            if payload.base_version != current_version:
                raise _stale_scope(db, project_id)
            row = ProjectScopeVersion(
                project_id=project_id,
                version=current_version + 1,
                in_scope=payload.in_scope,
                out_of_scope=payload.out_of_scope,
                boundaries=payload.boundaries,
                author=payload.author,
            )
            db.add(row)
            db.flush()
            out = brief_module.scope_out(row)
    except IntegrityError:
        with session_scope(engine) as db:
            raise _stale_scope(db, project_id) from None
    return out


@router.get("/{project_id}/scope/versions")
def list_project_scope_versions(project_id: str, request: Request) -> list[dict]:
    """The scope's versions, newest first: metadata only."""
    with session_scope(request.app.state.engine) as db:
        _get_project(db, project_id)
        rows = db.exec(
            select(ProjectScopeVersion)
            .where(ProjectScopeVersion.project_id == project_id)
            .order_by(ProjectScopeVersion.version.desc())
        ).all()
        return [
            {
                "version": r.version,
                "author": r.author,
                "created_at": as_utc_iso(r.created_at),
            }
            for r in rows
        ]
