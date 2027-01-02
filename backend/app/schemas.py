"""API request/response schemas."""

import re
from datetime import UTC, date, datetime
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    field_validator,
    model_validator,
)

from .models import StoryChangeType, StoryExecution, StoryGate, StoryKind, StoryPriority


def as_utc_iso(dt: datetime) -> str:
    """Serialize a datetime as ISO-8601 with an explicit UTC offset.

    SQLite round trips hand back naive datetimes (the stored values are UTC
    but the tzinfo is lost), so naive values are *assumed* UTC — never
    shifted. Aware values pass through untouched. This one helper backs both
    the Pydantic response models (via `UtcDatetime`) and the hand-built
    payloads (story/note SSE dicts), so REST and `/stories/events` emit the
    same shape."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.isoformat()


def _utc_iso(dt: datetime) -> str:
    return as_utc_iso(dt)


UtcDatetime = Annotated[datetime, PlainSerializer(_utc_iso)]
"""Datetime field type that always serializes with an explicit UTC offset."""


class ModelInfo(BaseModel):
    id: str = Field(description="Canonical model id: provider/model")
    model_id: str = Field(description="Provider-local model id; may contain slashes")
    skill: str = "medium"
    cost: str = "medium"
    enabled: bool = True


class ProviderOut(BaseModel):
    id: str
    display_name: str
    kind: str
    configured: bool
    enabled: bool = True
    protected: bool = False
    base_url: str | None = None
    models: list[ModelInfo]


class ModelsOut(BaseModel):
    default_model: str
    providers: list[ProviderOut]


class HealthOut(BaseModel):
    """Probe payload, shared by /health and /health/live. `status` is the
    answering endpoint's verdict: /health stays 'ok'/200 while the process
    serves (its stall signal is body-only, for the board banner);
    /health/live answers 'unhealthy'/503 when the last completed tick is
    older than max(600 s, 10x the poll interval) — a really dead loop, never
    a legitimately long tick."""

    status: str
    version: str
    # last COMPLETED scheduler tick (ISO UTC); None before the runner's
    # first stamp. The board banner renders it as "stalled since".
    scheduler_last_tick: str | None = None
    scheduler_stalled: bool = False
    # worker image staleness (/health only); never changes status or the code
    worker_image: str | None = None
    worker_image_age_days: int | None = None
    worker_image_newest: str | None = None
    worker_image_stale: bool = False
    worker_image_warning: str | None = None


class VersionOut(BaseModel):
    version: str


# ---- stories ---------------------------------------------------------


class ProposalIn(BaseModel):
    """A scope-growth proposal: what grows, why, and the stories it unlocks."""

    model_config = ConfigDict(extra="forbid")

    grows: str = Field(min_length=1, max_length=2000)
    why: str = Field(min_length=1, max_length=2000)
    unlocks: list[str] = Field(default_factory=list, description="Story ids it unlocks")


def _check_change_type(value: str | None) -> str | None:
    if value is not None and value not in StoryChangeType.ALL:
        raise ValueError(f"change_type must be one of {list(StoryChangeType.ALL)}")
    return value


ASK_FIELDS = ("asked_by", "asked_at", "asked_words", "done_when")
_ASK_LIMITS = {"asked_by": 100, "asked_words": 500, "done_when": 300}
_ASK_SINGLE_LINE = ("asked_by", "done_when")


def one_line_or_400(name: str, value: str | None, limit: int) -> str:
    """Stripped, non-empty, single-line text of at most `limit` characters, else 400."""
    text = (value or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail=f"{name} is required")
    if "\n" in text or "\r" in text:
        raise HTTPException(status_code=400, detail=f"{name} must be a single line")
    if len(text) > limit:
        raise HTTPException(status_code=400, detail=f"{name} must be at most {limit} characters")
    return text


def apply_ask_fields(target, payload) -> dict:
    """Validate the ask fields the payload sets and write them onto a Story or Epic.

    Strips whitespace, an empty value clears, asked_at defaults to today (UTC) once
    asked_by is set. Returns the applied values; raises 400 on a bad value."""
    applied: dict = {}
    for name in ASK_FIELDS:
        if name not in payload.model_fields_set:
            continue
        value = getattr(payload, name)
        if name == "asked_at":
            applied[name] = value
            continue
        text = (value or "").strip()
        if text:
            if name in _ASK_SINGLE_LINE and ("\n" in text or "\r" in text):
                raise HTTPException(status_code=400, detail=f"{name} must be a single line")
            if len(text) > _ASK_LIMITS[name]:
                raise HTTPException(
                    status_code=400,
                    detail=f"{name} must be at most {_ASK_LIMITS[name]} characters",
                )
        applied[name] = text or None
    for name, value in applied.items():
        setattr(target, name, value)
    if target.asked_by and target.asked_at is None:
        target.asked_at = datetime.now(UTC).date()
    if "asked_at" in applied or target.asked_at is not None and "asked_by" in applied:
        applied["asked_at"] = target.asked_at.isoformat() if target.asked_at else None
    return applied


class AskFulfil(BaseModel):
    note: str = Field(default="", description="One line, 1 to 300 characters")


class DropAsk(BaseModel):
    reason: str = Field(default="", description="One line, 1 to 300 characters")
    by: str = Field(max_length=100)


class LiveWhenBody(BaseModel):
    """The switch a landed story waits on, set by the coordinator."""

    state: Literal["shadow", "off", "live"]
    reason: str = Field(max_length=2000)
    by: str = Field(max_length=100)
    live_when: str | None = Field(default=None, max_length=300)
    by_date: date | None = None

    @field_validator("reason", "by")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be blank")
        return v.strip()

    @model_validator(mode="after")
    def _switch_needs_text_and_date(self):
        self.live_when = (self.live_when or "").strip() or None
        if self.state != "live" and (self.live_when is None or self.by_date is None):
            raise ValueError("live_when and by_date are required for shadow and off")
        return self


class StoryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=20_000)
    acceptance: str = Field(default="", max_length=20_000)
    project_id: str | None = Field(default=None, description="Workspace this story runs in")
    project: str | None = Field(
        default=None,
        description="project id, id prefix (8+ chars) or name; alias of project_id",
    )
    asked_by: str | None = Field(default=None, description="Who asked for it (owner name)")
    asked_at: date | None = Field(default=None, description="Date asked; defaults to today")
    asked_words: str | None = Field(default=None, description="The asker's own words, <= 500")
    done_when: str | None = Field(default=None, description="One line: what done means, <= 300")
    epic_id: str | None = Field(default=None)
    depends_on: list[str] = Field(default_factory=list, description="Story ids this waits on")
    refs: list[str] = Field(
        default_factory=list,
        description="Read-only references: <project>:<path> or story:<id>",
    )
    model: str | None = Field(
        default=None, description="Canonical model id; omitted = settings default_model"
    )
    skill: str | None = Field(
        default=None, deprecated=True,
        description="Removed: skill routing is gone; sending it returns 400",
    )
    execution: str | None = Field(
        default=None,
        validation_alias=AliasChoices("execution", "execution_override"),
        description='"internal" = server runner pipeline; "external" = an '
        'outside agent claims/completes it (code lands via PR/CI). Omit/None '
        "= inherit the project's executor. `execution_override` is accepted "
        "as an alias (the field StoryOut exposes for the raw override).",
    )
    kind: str = Field(
        default=StoryKind.CODE,
        description='"code" = full pipeline (worktree + merge); "info" = document '
        "deliverable, approval finishes it; " + '"prep" = child stories',
    )
    max_tool_calls: int | None = Field(
        default=None,
        ge=1,
        le=160,
        description="Per-run tool-call budget for this story's coder; "
        "None = inherit the app's tools_max_calls setting",
    )
    priority: str = Field(
        default=StoryPriority.NORMAL,
        description='"normal" (default) or "urgent". '
        "Queued stories are picked up in this order: in flight at a restart, past the start "
        "wait limit (startable for SLOT_WAIT_LIMIT_S, one hour, without starting), other "
        "urgent, other normal; within the first two groups urgent goes first.",
    )
    change_type: str = Field(
        default=StoryChangeType.NORMAL,
        description='"normal" (default), "move_only" or "refactor"',
    )
    filed_by: str | None = Field(default=None, max_length=200)
    tier: int | None = Field(default=None, ge=1, le=3, description="1, 2 or 3")
    tier_reason: str | None = Field(default=None, max_length=2000)
    status: str | None = Field(default=None, description='"backlog" or "unrefined"')
    proposal: ProposalIn | None = Field(
        default=None,
        description="Scope-growth proposal; forces tier 3 and status proposed",
    )
    gate_spec: str | None = Field(
        default=None,
        description='"human" (default) = the operator approves the spec; '
        '"auto" = machine checks only, a failed check parks the story at '
        "the gate. None = the project's default_gate_spec.",
    )
    gate_code: str | None = Field(
        default=None,
        description='"human" (default) = the operator approves the code; '
        '"auto" = machine checks only, a failed check parks the story at '
        "the gate. None = the project's default_gate_code.",
    )

    @field_validator("gate_spec", "gate_code")
    @classmethod
    def _gate_must_be_known(cls, value: str | None) -> str | None:
        if value is not None and value not in StoryGate.ALL:
            raise ValueError(f"gate must be one of {list(StoryGate.ALL)}")
        return value

    @field_validator("priority")
    @classmethod
    def _priority_must_be_known(cls, value: str | None) -> str | None:
        if value is not None and value not in StoryPriority.ALL:
            raise ValueError(f"priority must be one of {list(StoryPriority.ALL)}")
        return value

    _change_type_must_be_known = field_validator("change_type")(_check_change_type)

    @field_validator("status")
    @classmethod
    def _status_backlog_or_unrefined(cls, value: str | None) -> str | None:
        if value is not None and value not in ("backlog", "unrefined"):
            raise ValueError("status must be backlog or unrefined")
        return value


class StoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    priority: str | None = Field(
        default=None,
        description="normal | urgent; changeable in any status except done",
    )
    change_type: str | None = Field(
        default=None,
        description="normal | move_only | refactor; while the story is still editable",
    )
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=20_000)
    acceptance: str | None = Field(default=None, max_length=20_000)
    model: str | None = None
    asked_by: str | None = Field(default=None, description="Who asked for it (owner name)")
    asked_at: date | None = Field(default=None, description="Date asked; defaults to today")
    asked_words: str | None = Field(default=None, description="The asker's own words, <= 500")
    done_when: str | None = Field(default=None, description="One line: what done means, <= 300")
    epic_id: str | None = None
    depends_on: list[str] | None = None
    refs: list[str] | None = None
    wait_until: datetime | None = Field(
        default=None,
        description="Park the story in waiting until this UTC date (naive counts as UTC); "
        "needs wait_reason, from failed, backlog or queued",
    )
    wait_reason: str | None = Field(default=None, description="One line: why it waits")
    wait_then: str | None = Field(
        default=None, description="queued (default) or backlog: where it returns to"
    )
    execution: str | None = Field(
        default=None,
        description="Switch internal/external while the story is still editable",
    )
    kind: str | None = Field(
        default=None,
        description="Switch code/info/prep while the story is still editable",
    )
    max_tool_calls: int | None = Field(
        default=None,
        ge=1,
        le=160,
        description="Per-run tool-call budget; null clears the override "
        "(inherit the app setting). Explicit key = explicit intent.",
    )
    gate_spec: str | None = Field(
        default=None,
        description="Switch the SPEC gate human/auto while the story is "
        "still editable; an explicit null clears back to the project default",
    )
    gate_code: str | None = Field(
        default=None,
        description="Switch the CODE gate human/auto while the story is "
        "still editable; an explicit null clears back to the project default",
    )
    waiting_on: str | None = Field(
        default=None,
        description="Who the story waits on; settable in any status, alone in "
        "its PATCH; an explicit null or empty value clears all waiting fields",
    )
    waiting_question: str | None = Field(
        default=None, description="One line, 1 to 300 characters; required with waiting_on"
    )

    @field_validator("gate_spec", "gate_code")
    @classmethod
    def _gate_must_be_known(cls, value: str | None) -> str | None:
        if value is not None and value not in StoryGate.ALL:
            raise ValueError(f"gate must be one of {list(StoryGate.ALL)}")
        return value

    @field_validator("priority")
    @classmethod
    def _priority_must_be_known(cls, value: str | None) -> str | None:
        if value is not None and value not in StoryPriority.ALL:
            raise ValueError(f"priority must be one of {list(StoryPriority.ALL)}")
        return value

    _change_type_must_be_known = field_validator("change_type")(_check_change_type)


# left out of the light list and of SSE story events
HEAVY_KEYS = (
    "description",
    "acceptance",
    "spec",
    "spec_history",
    "verify_result",
    "ai_review",
    "coder_note",
)
ERROR_START = 300


class StoryLightOut(BaseModel):
    """One row of GET /stories?view=light: no long texts. Null fields and an
    empty `running_tools` are left out of the response."""

    id: str
    title: str
    status: str
    kind: str
    project_id: str | None
    epic_id: str | None
    promote_of_epic: str | None
    depends_on: list[str]
    schedule_id: str | None
    filed_by: str | None
    created_by: str
    created_at: UtcDatetime
    updated_at: UtcDatetime
    model: str | None
    skill: str | None
    priority: str
    execution: str
    claimed_by: str | None
    claimed_at: UtcDatetime | None
    base_ref: str | None
    slot_state: str | None
    running_tools: list[dict] = []
    queue_position: int | None = None
    waiting_behind: int | None = None
    live_state: str | None
    merged_state: str | None
    merged_sha: str | None
    merged_branch: str | None
    discard_reason: str | None
    no_code_reason: str | None
    ai_verdict: str | None
    fail_kind: str | None
    error: str | None
    land_wait: str | None
    wait_until: str | None
    wait_reason: str | None


class StoryOut(BaseModel):
    id: str
    title: str
    description: str
    acceptance: str
    status: str
    live_at: str | None = None
    live_state: str | None = None
    live_version: str | None = None
    live_when: str | None = None
    live_when_state: str | None = None
    live_when_since: str | None = None
    live_when_by: str | None = None
    ask_dropped_at: str | None = None
    ask_dropped_reason: str | None = None
    project_id: str | None
    epic_id: str | None
    promote_of_epic: str | None = None
    epic_title: str | None = None
    target_branch: str | None = None
    epic_defaulted: bool = False
    depends_on: list[str] = []
    refs: list[str] = []
    warnings: list[str] = []
    repo_pins: dict[str, str] = {}
    provides: list[str] = []
    consumer_story_id: str | None = None
    no_consumer_reason: str | None = None
    assignee: str | None = None
    due: date | None = None
    parent_story_id: str | None = None
    model: str | None
    skill: str | None
    created_by: str
    filed_by: str | None = None
    schedule_id: str | None = None
    tier: int | None = None
    tier_reason: str | None = None
    tier_decided_by: str | None = None
    proposal_grows: str | None = None
    proposal_why: str | None = None
    proposal_unlocks: list[str] | None = None
    priority: str = StoryPriority.NORMAL
    change_type: str = StoryChangeType.NORMAL
    execution: str = StoryExecution.INTERNAL
    execution_override: str | None = Field(
        default=None,
        description="Raw per-story override (null = inherit Project.executor); "
        "`execution` above is the resolved/effective value",
    )
    kind: str = StoryKind.CODE
    claimed_by: str | None = None
    claimed_at: UtcDatetime | None = None
    spec: str | None
    spec_version: int
    spec_rejects: int = Field(
        default=0,
        description="Consecutive AI-review rejections since the last approval",
    )
    spec_history: list[dict] = Field(
        default_factory=list,
        description="[{version, verdict, reason, timestamp}] per spec version",
    )
    base_ref: str | None
    branch: str | None = Field(
        default=None,
        description=(
            "fubala/<id> branch carrying the story's executed work — set for "
            "internal stories with a pinned base_ref; survives cancellation "
            "(a wip commit preserves the worktree's changes)"
        ),
    )
    max_tool_calls: int | None = Field(
        default=None,
        description="Per-story coder tool budget; null = the app default applies",
    )
    proposed_max_tool_calls: int | None = Field(
        default=None,
        description=(
            "Coder tool budget proposed by the spec writer; an approve without "
            "max_tool_calls applies it when the story has no budget yet"
        ),
    )
    proposed_max_tool_calls_reason: str | None = Field(
        default=None, description="The spec writer's reason for the proposed budget"
    )
    gate_spec: str = Field(
        default=StoryGate.HUMAN,
        description="SPEC gate mode: human (default) or auto (machine checks)",
    )
    gate_code: str = Field(
        default=StoryGate.HUMAN,
        description="CODE gate mode: human (default) or auto (machine checks)",
    )
    human_rejected: bool = Field(
        default=False,
        description="True once a human rejected this story at any gate; "
        "permanently disables both auto gates",
    )
    slot_state: str | None = Field(
        default=None,
        description="In-memory slot state: working (holds a model slot), "
        "waiting_tests (queued for or running verify), waiting_slot (queued "
        "for a model slot), or null",
    )
    verify_result: dict | None = Field(
        default=None, description="Verify stage outcome (passed/command/attempts/output)"
    )
    ai_review: str | None
    ai_verdict: str | None
    coder_note: str | None = None
    scope_verdict: str | None = None
    scope_verdict_reason: str | None = None
    scope_verdict_at: str | None = None
    approved_by: str | None
    error: str | None
    fail_kind: str | None = Field(
        default=None,
        description=(
            "'deliberate' when the session failed on purpose, 'headless_crash' "
            "when the coder CLI exited non-zero unexplained"
        ),
    )
    waiting_on: str | None = None
    waiting_question: str | None = None
    waiting_since: str | None = None
    wait_reason: str | None = None
    wait_until: str | None = None
    wait_then: str | None = None
    asked_by: str | None = None
    asked_at: str | None = None
    asked_words: str | None = None
    done_when: str | None = None
    fulfilled_at: str | None = None
    fulfilled_note: str | None = None
    deliberate_fail_count: int = Field(default=0, description="Deliberate fails so far")
    last_fail_tokens: int | None = Field(
        default=None, description="Tokens spent by the last deliberate-fail run"
    )
    pr_url: str | None = Field(
        default=None,
        description="Pull request URL (push+PR delivery; set once a PR is open)",
    )
    pr_index: int | None = Field(
        default=None,
        description="Gitea PR number; key for land polling and retry-land",
    )
    pushed_sha: str | None = Field(
        default=None,
        description="Branch head pushed to the remote at approve time",
    )
    merged: bool | None = None
    merged_sha: str | None = None
    merged_branch: str | None = None
    approved_sha: str | None = None
    no_code_reason: str | None = None
    discard_reason: str | None = None
    merged_state: str | None = Field(
        default=None,
        description="yes | no | discarded | no_code | not_checked; null for info, prep and task",
    )
    land_wait: str | None = Field(
        default=None, description="Why a landing story waits on a lasting unknown git check"
    )
    created_at: UtcDatetime
    updated_at: UtcDatetime
    queue_position: int | None = Field(
        default=None,
        description=(
            "1-based launch order among queued internal stories with "
            "dependencies met; None for deps-blocked/external queued stories "
            "and for SSE snapshots published before a list fetch. After "
            "launch, slot grants follow SlotPool project fair share (lowest "
            "held/weight per project, max_slots cap; in the test pool "
            "landing stories go first, see SlotPool), so this is not the "
            "grant order"
        ),
    )
    running_tools: list[dict] = Field(
        default_factory=list,
        description=(
            "Open coder tool calls of an executing story, oldest first: "
            "{call_id, name, args, started_at, timeout_s}; empty otherwise "
            "and in SSE snapshots"
        ),
    )
    waiting_behind: int | None = Field(
        default=None,
        description=(
            "How many internal slots are busy (in_progress/executing/ai_review)"
            " — the N in 'waiting for a slot (N busy)'"
        ),
    )
    freeze_reason: str | None = Field(
        default=None,
        description=(
            "Why the review-cycle soft freeze holds this queued story (cycle id"
            " and review story id); None when not frozen, outside GET"
            " /stories/{id} and in SSE snapshots"
        ),
    )


class StoryEventOut(BaseModel):
    id: int
    # kinds include run-transparency activity events (round | tool_call |
    # tool_result); `data` stays a JSON string so each kind carries its own
    # shape — clients parse per kind (see frontend StoryActivityEvent)
    kind: str = Field(
        description="created | status | spec | error | note | verify | round | "
        "tool_call | tool_result"
    )
    data: str = Field(description="JSON payload; shape varies by kind")
    created_at: UtcDatetime


class DiscardOut(BaseModel):
    """A recorded throw-away of unmerged code (the diff has its own route)."""

    id: int
    story_id: str
    story_title: str
    project_id: str | None
    action: str
    reason: str
    by: str
    actor_role: str
    created_at: UtcDatetime
    branch: str
    commit: str
    commit_count: int
    file_count: int
    lines_added: int
    lines_removed: int
    replaced_by: str | None
    tree_hash: str


class BlockingStory(BaseModel):
    id: str
    title: str
    status: str


class StoryTaskOut(BaseModel):
    id: str
    title: str
    status: str
    assignee: str | None = None
    due: date | None = None


class TaskCreate(BaseModel):
    """Coordinator-only work item (Story kind task)."""

    title: str = Field(min_length=1, max_length=200)
    description: str = ""
    parent_story: str | None = Field(default=None, description="Parent story id")
    due: date | None = None
    assignee: str | None = Field(default=None, max_length=100)
    epic: str | None = Field(default=None, description="Epic id")
    project: str | None = Field(default=None, description="Project id, prefix or name")


class CompleteBody(BaseModel):
    note: str = ""


class StoryNoteCreate(BaseModel):
    body: str = Field(min_length=1)
    author: str | None = Field(default=None, max_length=100)
    as_feedback: bool = Field(
        default=False,
        description=(
            "Mark this note as operator feedback: a reason-shaped note event is "
            "recorded too, so the next spec/coder run sees it without a reject"
        ),
    )


class StoryNoteOut(BaseModel):
    id: int
    story_id: str
    body: str
    author: str
    created_at: UtcDatetime
    as_feedback: bool = False
    seen_by_coder: bool = False


class EvidenceVerifyIn(BaseModel):
    """How the external executor checked its own work."""

    passed: bool
    command: str = Field(default="", max_length=2_000)
    output: str = Field(default="", max_length=200_000)


class EvidenceOut(BaseModel):
    """Mirrors the stored JSON shape on Story.evidence."""

    code_diff: str = ""
    verify: EvidenceVerifyIn | None = None
    summary: str | None = None


class GateDecisionOut(BaseModel):
    """One gate decision; `actor_role` is null on an event from before roles
    were recorded."""

    event_id: int
    at: str
    decision: str
    gate: str
    by: str | None
    actor_role: str | None
    actor_label: str | None
    reason: str | None
    override_verify: bool
    review_skipped: bool
    text: str


class StoryDetailOut(StoryOut):
    decisions: list[GateDecisionOut] = []
    discards: list[DiscardOut] = []
    events: list[StoryEventOut] = []
    notes: list[StoryNoteOut] = []
    code_diff: str | None = Field(default=None, description="Worktree diff once executed")
    evidence: EvidenceOut | None = Field(
        default=None,
        description=(
            "Externally submitted outcome evidence; code_diff falls back to it "
            "when the story has no internal worktree"
        ),
    )
    tasks: list[StoryTaskOut] = Field(
        default_factory=list, description="Tasks with this story as parent"
    )
    blocking: list[BlockingStory] = Field(
        default_factory=list, description="Unfinished dependencies"
    )
    coordinator_lines: list[str] = Field(
        default_factory=list,
        description=(
            "Spec lines naming coordinator work (code story at the spec gate only); "
            "file them with create_task"
        ),
    )


class StoryCompactVerify(BaseModel):
    passed: bool | None = None
    applicable: bool = True
    passed_count: int | None = None
    failed_count: int | None = Field(default=None, description="failed + errors")
    skipped_count: int | None = None
    exit_code: int | None = None
    output_tail: str = Field(default="", description="Last 30 lines of the output")
    reused: bool = False
    ran_at: str | None = None
    base: str | None = None


class StoryCompactDiffstat(BaseModel):
    path: str
    added: int
    removed: int


class StoryCompactEvent(BaseModel):
    kind: str
    created_at: UtcDatetime
    summary: str = Field(description="One line, at most 160 characters")


class StoryCompactOut(BaseModel):
    """Gate view of a story (GET /stories/{id}?view=compact): no patch text,
    the last 10 events, spec and description cut to 4000 characters."""

    id: str
    title: str
    project_id: str | None
    project: str | None = Field(default=None, description="Project name")
    status: str
    stage: str | None = Field(default=None, description="= slot_state")
    priority: str
    kind: str
    depends_on: list[str] = []
    error: str | None
    fail_kind: str | None
    freeze_reason: str | None = None
    pr_url: str | None
    merged: bool | None = None
    merged_sha: str | None = None
    merged_branch: str | None = None
    approved_sha: str | None = None
    no_code_reason: str | None = None
    discard_reason: str | None = None
    merged_state: str | None = None
    verify: StoryCompactVerify | None = None
    ai_verdict: str | None
    ai_review: str | None = Field(default=None, description="First 1500 characters")
    ai_review_truncated: bool = False
    coder_note: str | None = None
    discards: list[DiscardOut] = []
    decisions: list[GateDecisionOut] = []
    diffstat: list[StoryCompactDiffstat] = []
    events: list[StoryCompactEvent] = []
    tasks: list[StoryTaskOut] = []
    description: str
    description_truncated: bool = False
    spec: str | None
    spec_truncated: bool = False
    coordinator_lines: list[str] = Field(
        default_factory=list,
        description=(
            "Spec lines naming coordinator work (code story at the spec gate only); "
            "file them with create_task"
        ),
    )


class ApproveBody(BaseModel):
    by: str = Field(default="local", max_length=100)
    model: str | None = Field(
        default=None,
        description=(
            "Coder model switch at the SPEC gate only: allowed while the "
            "story is in human review with no executed work (no base_ref) "
            "and no external execution; 409 at the code gate. Validated "
            "against the model registry (400 on an unknown model)."
        ),
    )
    override_verify: bool = Field(
        default=False,
        description=(
            "Operator override of a failed verify stage: requires a "
            "justification, and is recorded in the story's events"
        ),
    )
    justification: str = Field(
        default="",
        max_length=4_000,
        description="Why the failed verify is acceptable (required with override_verify)",
    )
    consumer_story_id: str | None = Field(
        default=None,
        description=(
            "Code gate only: the story (any project) that uses the capability "
            "this story provides; 422 when it does not exist"
        ),
    )
    no_consumer_reason: str | None = Field(
        default=None,
        max_length=300,
        description="Code gate only: why a provided capability has no consumer yet",
    )
    max_tool_calls: int | None = Field(
        default=None,
        ge=1,
        le=160,
        description=(
            "Per-story tool budget bump at the SPEC gate only: allowed while "
            "the story is in human review with no executed work (no base_ref) "
            "and no external execution; 409 at the code gate. Omitted/None "
            "leaves the stored value untouched."
        ),
    )


class RejectBody(BaseModel):
    by: str = Field(default="local", max_length=100)
    reason: str = Field(min_length=1, max_length=2_000)


class CancelBody(BaseModel):
    by: str = Field(default="local", max_length=100)


class UnqueueBody(BaseModel):
    by: str = Field(default="local", max_length=100)
    reason: str | None = Field(default=None, max_length=2000)


class RetryBody(BaseModel):
    """Operator retry: pick the pipeline stage a failed/backlog/queued story
    resumes at. `stage` is validated by the endpoint (it maps onto StoryStatus
    values, but only the retryable subset is accepted)."""

    stage: str = Field(
        description=(
            "ai_review | human_review | executing | queued | landing. "
            "spec and base_ref are always kept; to throw the spec away use "
            "POST /stories/{id}/re-spec"
        ),
    )
    by: str = Field(default="local", max_length=100)
    fresh_branch: bool = Field(
        default=False,
        description=(
            "queued/executing only: delete the story's local and remote branch, "
            "close its PR and rebuild from the current tip of its target branch"
        ),
    )
    reason: str | None = Field(
        default=None,
        description=(
            "Required when fresh_branch throws away unmerged code, and to run an "
            "INCOMPLETE review again (stage ai_review from human_review)"
        ),
    )
    replaced_by: str | None = Field(default=None, max_length=200)


class DiscardBody(BaseModel):
    """Who discards, and why: the reason is required with unmerged code."""

    by: str = Field(default="local", max_length=100)
    reason: str | None = None
    replaced_by: str | None = Field(default=None, max_length=200)


class ReSpecBody(BaseModel):
    """Operator re-spec: wipe the generated spec and worktree pin, back to
    queued so the pipeline regenerates the spec from scratch."""

    by: str = Field(default="local", max_length=100)
    reason: str | None = None
    replaced_by: str | None = Field(default=None, max_length=200)


class RetryLandBody(BaseModel):
    """Operator retry of a push+PR landing: Gitea updates the PR branch from
    its base and the story goes back to `landing` under the poller."""

    by: str = Field(default="local", max_length=100)


class AcceptBody(BaseModel):
    """Coordinator triage: unrefined -> backlog, with optional edits."""

    by: str = Field(max_length=100)
    title: str | None = None
    description: str | None = None
    acceptance: str | None = None

    @field_validator("by")
    @classmethod
    def _by_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("by must not be empty")
        return v

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, v: str | None) -> str | None:
        if v is not None and not v.strip():
            raise ValueError("title must not be empty")
        return v


class CloseNoCodeBody(BaseModel):
    by: str = Field(min_length=1, max_length=100)
    reason: str = Field(max_length=2000)


class ConfirmLandedBody(BaseModel):
    """Coordinator closes a land-failed story whose work is on the target."""

    merge_sha: str = Field(max_length=64)
    by: str = Field(max_length=100)
    note: str | None = None

    @field_validator("merge_sha", "by")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be blank")
        return v.strip()

    @field_validator("merge_sha")
    @classmethod
    def _merge_sha_is_hex(cls, v: str) -> str:
        if not re.fullmatch(r"[0-9a-fA-F]{7,64}", v):
            raise ValueError("merge_sha must be a hex commit sha")
        return v


class DeclineBody(BaseModel):
    """Coordinator triage: unrefined -> superseded with a required reason."""

    by: str = Field(max_length=100)
    reason: str

    @field_validator("by", "reason")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be empty")
        return v


class PostponeBody(BaseModel):
    """A human postpones an open review cycle, once, with a required reason."""

    reason: str
    by: str = Field(default="local", max_length=100)

    @field_validator("reason")
    @classmethod
    def _reason_not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must not be empty")
        return v


class AbandonCycleBody(BaseModel):
    """A human abandons an open review cycle, with a required reason."""

    reason: str
    by: str = Field(default="local", max_length=100)

    @field_validator("reason")
    @classmethod
    def _reason_not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must not be empty")
        return v


class VetoBody(BaseModel):
    """Owner vetoes a tier-2 story: it moves to proposed (tier 3) with a reason."""

    reason: str


class ProposalReleaseBody(BaseModel):
    """Owner releases a parked proposal: proposed -> backlog, reason optional."""

    reason: str | None = None


class ProposalDeclineBody(BaseModel):
    """Owner declines a parked proposal: proposed -> superseded with a reason."""

    reason: str


class MergeIntoBody(BaseModel):
    """Coordinator triage: fold an unrefined story into an existing target."""

    by: str = Field(max_length=100)
    target: str

    @field_validator("by", "target")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be empty")
        return v


class SupersedeBody(BaseModel):
    """Operator close of a failed, human-review, backlog, queued, blocked or unrefined
    story as superseded: its work was made irrelevant by another story (a
    duplicate, a hand-landed fix, an abandoned direction). `superseded_by`
    names the superseding story id OR a free-text note — whichever the
    operator has; both land in the event trail alongside `by`. Refused with
    409 while live stories (not done/superseded) still depend on the story.
    Running statuses are refused too: cancel is only for in-flight runs."""

    by: str = Field(
        default="local",
        max_length=100,
        description="Operator identity closing the story",
    )
    superseded_by: str = Field(
        default="",
        max_length=200,
        description="Story id or note naming what made this work irrelevant",
    )
    reason: str

    @field_validator("reason")
    @classmethod
    def _reason_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be empty")
        return v


class PingOut(BaseModel):
    ping: str
