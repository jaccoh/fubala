"""Application settings API (get / patch, plus prompt defaults)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from .. import retention
from ..pods import parse_cpu_millicores, parse_memory_bytes
from ..providers.claude_code import is_cli_provider
from ..registry import UnknownModelError
from ..settings_store import (
    DEFAULTS,
    get_api_token,
    load_settings,
    prompt_defaults,
    save_settings,
)

router = APIRouter(prefix="/settings", tags=["settings"])

EFFORT_PATTERN = "^(low|medium|high|xhigh|max)?$"
# an image tag (not a full reference): empty, or [A-Za-z0-9_][A-Za-z0-9_.-]{0,127}
WORKER_IMAGE_PATTERN = r"^([A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?$"
# "" is a real value for these (no flag / the story model), so unlike the other
# settings an empty string is kept as "" instead of being normalised to None
CPU_PATTERN = r"^(\d+m|\d+(\.\d+)?)$"
MEMORY_PATTERN = r"^\d+(Mi|Gi)$"
WORKER_RESOURCE_KEYS = (
    "worker_cpu_request",
    "worker_cpu_limit",
    "worker_memory_request",
    "worker_memory_limit",
    "worker_test_memory_cap",
)
CPU_BOUNDS = (100, 16000)  # millicores
MEMORY_BOUNDS = (256 << 20, 32 << 30)  # bytes
PHASE_MODEL_KEYS = ("spec_model", "review_model", "review_model_alternative")
PHASE_EFFORT_KEYS = ("spec_effort", "code_effort", "review_effort")


class AppSettingsOut(BaseModel):
    default_model: str | None
    owner_name: str
    model_slots: int
    test_slots: int
    # None = 2 x test_slots, 0 = off
    max_waiting_for_tests: int | None
    # deprecated alias of model_slots (one release): same value
    max_parallel_stories: int
    story_poll_interval: float
    auto_approve_after_ai_review: bool
    project_root: str | None
    chat_tools_enabled: bool
    spec_tools_enabled: bool
    tools_max_calls: int
    tools_timeout_seconds: float
    tools_deny_globs: str
    write_tools_enabled: bool
    permission_mode: str
    allowed_commands: str
    context_files: str
    verify_command: str
    verify_fix_rounds: int
    verify_timeout: float
    verify_drop_threshold_pct: float
    # bound on the spec -> ai_review reject loop: after this many consecutive
    # AI-review rejections the story parks at human_review instead of
    # re-queueing for another round
    spec_reject_limit: int
    spec_token_ceiling: int
    max_provider_retries: int
    self_update_enabled: bool
    spec_writer_prompt: str | None
    ai_reviewer_prompt: str | None
    api_auth_enabled: bool
    headless_timeout_seconds: float
    headless_test_timeout_seconds: float
    run_executor: str
    worker_image: str
    worker_fallback_parallel: int
    worker_pending_limit_s: int
    worker_cpu_request: str
    worker_cpu_limit: str
    worker_memory_request: str
    worker_memory_limit: str
    worker_test_memory_cap: str
    # Claude Max per-phase model and --effort; "" = story model / no flag
    spec_model: str
    review_model: str
    review_model_alternative: str
    spec_effort: str
    code_effort: str
    review_effort: str
    review_max_tool_calls: int
    review_session_timeout_seconds: int
    review_test_budget_seconds: int
    retention_enabled: bool
    retention_worktree_days: int
    retention_headless_days: int
    retention_cache_limit_gib: float
    retention_db_backup_days: int
    memory_capture_backfill_days: int
    memory_model: str
    memory_weekly_token_cap: int
    memory_batch_runs_per_day: int
    spec_max_output_tokens: int | None
    # last 4 chars of the API token; None when no token is configured.
    # The full token is returned exactly once, by POST /auth/token.
    api_token_hint: str | None


class AppSettingsUpdate(BaseModel):
    default_model: str | None = Field(default=None)
    owner_name: str | None = Field(
        default=None,
        description="name of the owner, trimmed, 1-100 characters; null resets to the default",
    )

    @field_validator("owner_name")
    @classmethod
    def _owner_name_valid(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value or len(value) > 100:
            raise ValueError("owner_name must be 1-100 characters after trimming")
        return value

    model_slots: int | None = Field(
        default=None, ge=1, le=16, description="max LLM calls generating at once"
    )
    test_slots: int | None = Field(
        default=None, ge=1, le=16, description="max verify runs at once"
    )
    max_waiting_for_tests: int | None = Field(
        default=None,
        ge=0,
        description="start no new normal coder run while this many stories wait for a "
        "test slot; 0 = off, null = 2 x test_slots",
    )
    max_parallel_stories: int | None = Field(
        default=None, ge=1, le=16, description="deprecated alias of model_slots"
    )
    story_poll_interval: float | None = Field(default=None, ge=0.05, le=60)
    auto_approve_after_ai_review: bool | None = None
    project_root: str | None = None
    chat_tools_enabled: bool | None = None
    spec_tools_enabled: bool | None = None
    tools_max_calls: int | None = Field(default=None, ge=1, le=160)
    tools_timeout_seconds: float | None = Field(default=None, ge=5, le=7200)
    tools_deny_globs: str | None = None
    write_tools_enabled: bool | None = None
    permission_mode: str | None = Field(
        default=None, description="ask | skip | strict", pattern="^(ask|skip|strict)$"
    )
    allowed_commands: str | None = None
    context_files: str | None = None
    verify_command: str | None = Field(
        default=None, description="run in the worktree after the coder; empty = skip"
    )
    verify_fix_rounds: int | None = Field(default=None, ge=0, le=5)
    verify_timeout: float | None = Field(default=None, ge=10, le=7200)
    verify_drop_threshold_pct: float | None = Field(default=None, ge=0, le=100)
    spec_token_ceiling: int | None = Field(
        default=None,
        ge=0,
        le=10_000_000,
        description=(
            "tokens (input + output + cache creation) after which a Claude Code "
            "spec session is killed and the story fails; 0 = off"
        ),
    )
    spec_reject_limit: int | None = Field(
        default=None,
        ge=0,
        le=10,
        description=(
            "max consecutive AI-review rejections before the story parks at "
            "human_review; 0 = never park (old unbounded behaviour)"
        ),
    )
    max_provider_retries: int | None = Field(
        default=None,
        ge=1,
        le=20,
        description="attempts before a transient provider error fails the story",
    )
    self_update_enabled: bool | None = None
    spec_writer_prompt: str | None = None
    ai_reviewer_prompt: str | None = None
    api_auth_enabled: bool | None = None
    headless_timeout_seconds: float | None = Field(
        default=None,
        ge=30,
        le=7200,
        description="wall-clock bound for one headless Claude Code child process",
    )
    headless_test_timeout_seconds: float | None = Field(
        default=None,
        ge=10,
        le=900,
        description="cut for a targeted test run inside a headless session",
    )
    run_executor: Literal["in_process", "verify", "pod"] | None = None
    worker_image: str | None = Field(
        default=None,
        description="tag of the fubala-worker image; empty = no worker pods",
        pattern=WORKER_IMAGE_PATTERN,
    )
    worker_fallback_parallel: int | None = Field(
        default=None,
        ge=0,
        le=16,
        description=(
            "max coder runs on the backend node at once when no dev node is free; "
            "0 = never; stories wait for the dev node"
        ),
    )
    worker_pending_limit_s: int | None = Field(
        default=None,
        ge=0,
        description=(
            "seconds a worker pod may stay Pending while only the dev node is allowed "
            "(worker_fallback_parallel 0) before it is deleted and the story requeues"
        ),
    )
    worker_cpu_request: str | None = Field(
        default=None, description="worker pod CPU request, e.g. 1500m", pattern=CPU_PATTERN
    )
    worker_cpu_limit: str | None = Field(
        default=None, description="worker pod CPU limit, e.g. 4", pattern=CPU_PATTERN
    )
    worker_memory_request: str | None = Field(
        default=None, description="worker pod memory request, e.g. 2Gi", pattern=MEMORY_PATTERN
    )
    worker_memory_limit: str | None = Field(
        default=None, description="worker pod memory limit, e.g. 6Gi", pattern=MEMORY_PATTERN
    )
    worker_test_memory_cap: str | None = Field(
        default=None,
        description="memory cap per test/mutation process in a worker pod, e.g. 2Gi",
        pattern=MEMORY_PATTERN,
    )
    spec_model: str | None = Field(
        default=None, description="provider/model for the spec phase; empty = the story model"
    )
    review_model: str | None = Field(
        default=None,
        description="provider/model for AI review and code review; empty = the story model",
    )
    review_model_alternative: str | None = Field(
        default=None,
        description="provider/model for a code review whose reviewer is the coder's model; "
        "empty = only say so in the review",
    )
    spec_effort: str | None = Field(
        default=None, description="claude_code --effort; empty = no flag", pattern=EFFORT_PATTERN
    )
    code_effort: str | None = Field(
        default=None, description="claude_code --effort; empty = no flag", pattern=EFFORT_PATTERN
    )
    review_effort: str | None = Field(
        default=None, description="claude_code --effort; empty = no flag", pattern=EFFORT_PATTERN
    )
    review_max_tool_calls: int | None = Field(
        default=None, ge=5, le=200, description="code review: turn / tool-call cap per session"
    )
    review_session_timeout_seconds: int | None = Field(
        default=None, ge=60, le=3600, description="code review: wall clock per session"
    )
    review_test_budget_seconds: int | None = Field(
        default=None,
        ge=60,
        le=3600,
        description="code review: budget for the changed tests and mutations",
    )
    retention_enabled: bool | None = None
    retention_worktree_days: int | None = Field(
        default=None, ge=1, le=365, description="days a done/superseded worktree is kept"
    )
    retention_headless_days: int | None = Field(
        default=None, ge=1, le=365, description="days headless transcripts are kept"
    )
    retention_cache_limit_gib: float | None = Field(
        default=None, ge=0.5, le=100, description="size cap of the home tool caches (GiB)"
    )
    retention_db_backup_days: int | None = Field(
        default=None, ge=1, le=365, description="days a .bak-* db copy is kept"
    )
    spec_max_output_tokens: int | None = Field(default=None, ge=256, le=131072)
    memory_capture_backfill_days: int | None = Field(
        default=None,
        ge=0,
        le=365,
        description="memory capture: read events this many days back, once (raise to apply)",
    )
    memory_model: str | None = Field(
        default=None,
        description="provider/model of the memory batch, flat-rate CLI providers only; empty = off",
    )
    memory_weekly_token_cap: int | None = Field(
        default=None,
        ge=0,
        le=10_000_000,
        description="tokens per week after which the memory batch stops",
    )
    memory_batch_runs_per_day: int | None = Field(
        default=None,
        ge=1,
        le=24,
        description="memory batch runs per day, evenly spaced from 02:00 UTC",
    )


def _settings_out(engine, data: dict) -> AppSettingsOut:
    """Settings + token hint; the full token never reaches this response."""
    token = get_api_token(engine)
    return AppSettingsOut(**data, api_token_hint=token[-4:] if token else None)


@router.get("", response_model=AppSettingsOut)
def get_settings(request: Request) -> AppSettingsOut:
    return _settings_out(
        request.app.state.engine, load_settings(request.app.state.engine)
    )


@router.patch("", response_model=AppSettingsOut)
def patch_settings(payload: AppSettingsUpdate, request: Request) -> AppSettingsOut:
    if payload.default_model:
        try:
            request.app.state.registry.resolve(payload.default_model)
        except UnknownModelError:
            raise HTTPException(
                status_code=400, detail=f"unknown model: {payload.default_model}"
            ) from None
    updates = payload.model_dump(exclude_unset=True)
    for key in PHASE_MODEL_KEYS:
        value = (updates.get(key) or "").strip()
        if value:
            try:
                request.app.state.registry.resolve(value)
            except UnknownModelError:
                raise HTTPException(
                    status_code=400, detail=f"{key}: unknown model: {value}"
                ) from None
    if wanted := (updates.get("memory_model") or "").strip():
        try:
            resolved = request.app.state.registry.resolve(wanted)
        except UnknownModelError:
            raise HTTPException(400, f"memory_model: unknown model: {wanted}") from None
        if not is_cli_provider(resolved.provider):
            raise HTTPException(400, f"memory_model: not a flat-rate CLI provider: {wanted}")
    # explicit null clears an override back to default
    updates = {
        k: (
            v.strip() or None
            if k.endswith("_prompt") or k in ("default_model", "project_root")
            else v
        )
        for k, v in updates.items()
    }
    # deprecated alias: a write to max_parallel_stories writes model_slots
    alias = updates.pop("max_parallel_stories", None)
    if alias is not None:
        updates.setdefault("model_slots", alias)
    for key in ("model_slots", "test_slots"):
        if key in updates and updates[key] is None:
            updates[key] = DEFAULTS[key]
    if "owner_name" in updates and updates["owner_name"] is None:
        updates["owner_name"] = DEFAULTS["owner_name"]
    if "run_executor" in updates and updates["run_executor"] is None:
        updates["run_executor"] = DEFAULTS["run_executor"]
    if "worker_fallback_parallel" in updates and updates["worker_fallback_parallel"] is None:
        updates["worker_fallback_parallel"] = DEFAULTS["worker_fallback_parallel"]
    if "worker_pending_limit_s" in updates and updates["worker_pending_limit_s"] is None:
        updates["worker_pending_limit_s"] = DEFAULTS["worker_pending_limit_s"]
    if "worker_fallback_parallel" in updates or "run_executor" in updates:
        merged = {**load_settings(request.app.state.engine), **updates}
        if merged.get("worker_fallback_parallel") == 0 and merged.get("run_executor") != "pod":
            raise HTTPException(
                400,
                "worker_fallback_parallel=0 needs run_executor=pod: otherwise the coder "
                "always runs in the API process and every story would wait forever",
            )
    for key in (
        "review_max_tool_calls",
        "review_session_timeout_seconds",
        "review_test_budget_seconds",
    ):
        if key in updates and updates[key] is None:
            updates[key] = DEFAULTS[key]
    for key in (
        "retention_enabled",
        "retention_worktree_days",
        "retention_headless_days",
        "retention_cache_limit_gib",
        "retention_db_backup_days",
        "memory_capture_backfill_days",
        "memory_model",
        "memory_weekly_token_cap",
        "memory_batch_runs_per_day",
    ):
        if key in updates and updates[key] is None:
            updates[key] = DEFAULTS[key]
    if "memory_model" in updates:
        updates["memory_model"] = updates["memory_model"].strip()
    if "worker_image" in updates:
        updates["worker_image"] = (updates["worker_image"] or "").strip()
    for key in (*PHASE_MODEL_KEYS, *PHASE_EFFORT_KEYS):
        if key in updates:
            # "" stays "" (story model / no flag); null resets to the default
            value = updates[key]
            updates[key] = DEFAULTS[key] if value is None else value.strip()
    if any(k in updates for k in WORKER_RESOURCE_KEYS):
        for key in WORKER_RESOURCE_KEYS:
            if key in updates and updates[key] is None:
                updates[key] = DEFAULTS[key]
        _check_worker_resources({**load_settings(request.app.state.engine), **updates})
    return _settings_out(request.app.state.engine, save_settings(request.app.state.engine, updates))


def _check_worker_resources(merged: dict) -> None:
    """Validate the merged request/limit pairs, so a one-sided patch is checked too."""
    for kind, parse, (lo, hi), unit in (
        ("cpu", parse_cpu_millicores, CPU_BOUNDS, "100m-16"),
        ("memory", parse_memory_bytes, MEMORY_BOUNDS, "256Mi-32Gi"),
    ):
        values = {}
        for side in ("request", "limit"):
            key = f"worker_{kind}_{side}"
            try:
                values[side] = parse(merged[key])
            except ValueError as e:
                raise HTTPException(status_code=400, detail=f"{key}: {e}") from None
            if not lo <= values[side] <= hi:
                raise HTTPException(
                    status_code=400, detail=f"{key}: {merged[key]} is outside {unit}"
                )
        if values["request"] > values["limit"]:
            raise HTTPException(
                status_code=400,
                detail=f"worker_{kind}_request must not exceed worker_{kind}_limit",
            )
    try:
        cap = parse_memory_bytes(merged["worker_test_memory_cap"])
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"worker_test_memory_cap: {e}") from None
    if not MEMORY_BOUNDS[0] <= cap <= MEMORY_BOUNDS[1]:
        raise HTTPException(
            status_code=400,
            detail=f"worker_test_memory_cap: {merged['worker_test_memory_cap']} is outside "
            "256Mi-32Gi",
        )
    if cap > parse_memory_bytes(merged["worker_memory_limit"]):
        raise HTTPException(
            status_code=400,
            detail="worker_test_memory_cap must not exceed worker_memory_limit",
        )


@router.get("/retention/preview")
def get_retention_preview(request: Request) -> dict:
    """Dry run of the retention sweep: what would go, with bytes. Deletes nothing."""
    runner = request.app.state.story_runner
    engine = request.app.state.engine
    return retention.plan(engine, load_settings(engine), set(runner._running)).as_dict()


@router.get("/disk-usage")
def get_disk_usage(request: Request) -> dict:
    """Bytes per area of the data volume (walks the trees: may take seconds)."""
    return retention.disk_usage(request.app.state.engine)


@router.get("/prompt_defaults")
def get_prompt_defaults() -> dict[str, str]:
    return prompt_defaults()
