"""Database models (SQLModel + SQLite)."""

from collections.abc import Mapping
from datetime import UTC, date, datetime
from uuid import uuid4

from sqlalchemy import Index, LargeBinary, UniqueConstraint, event, text
from sqlalchemy import inspect as sa_inspect
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(UTC)


def new_id() -> str:
    return uuid4().hex


class StoryStatus:
    """Story lifecycle. The runner owns in_progress -> ai_review ->
    human_review (or back to queued when the AI reviewer rejects); humans own
    queue/approve/reject. Push+PR delivery adds landing: approve pushes the
    branch and opens the PR, the poller watches it, and done only follows a
    real merge — a failed land comes back to human_review with the reason.
    External stories borrow the same statuses but the in_progress phase is
    owned by whatever outside agent claimed them (see Story.execution)."""

    BACKLOG = "backlog"
    QUEUED = "queued"
    IN_PROGRESS = "in_progress"
    AI_REVIEW = "ai_review"
    HUMAN_REVIEW = "human_review"
    EXECUTING = "executing"
    # push+PR delivery: the branch is pushed and the pull request is open,
    # but the PR has not merged yet. done only after Gitea reports merged.
    LANDING = "landing"
    DONE = "done"
    FAILED = "failed"
    # parked by a failed dependency, never picked up
    BLOCKED = "blocked"
    # operator-owned terminal state: this story's work was made irrelevant by
    # another one (a duplicate, a hand-landed fix, an abandoned direction).
    # Kept OUT of the failed lane and every pickup/retry set — it exists so
    # the failed lane holds only actionable failures.
    SUPERSEDED = "superseded"
    # Made by intake; waits for the project coordinator to accept it.
    UNREFINED = "unrefined"
    # Parked proposal: only a human releases (-> backlog) or declines
    # (-> superseded). In NO pickup, retry, resume or claim set.
    PROPOSED = "proposed"
    # Parked with a reason and a UTC end date; the scheduler sweep moves it to
    # wait_then when the date passes. In NO pickup, retry, resume or claim set.
    WAITING = "waiting"

    ALL = (
        BACKLOG, QUEUED, IN_PROGRESS, AI_REVIEW, HUMAN_REVIEW, EXECUTING,
        LANDING, DONE, FAILED, BLOCKED, SUPERSEDED, UNREFINED, PROPOSED, WAITING,
    )


class StoryExecution:
    """Who runs the story: the server's own pipeline, or an external agent.

    The *project* owns the default (Project.executor); a story's own
    execution value is an explicit override and NULL means "inherit the
    project's executor" (see effective_execution)."""

    INTERNAL = "internal"
    EXTERNAL = "external"
    # the CODE stage runs via the Claude Code CLI (headless) in the story's
    # worktree; everything else in the pipeline is identical. Like external,
    # accepted wherever "external" is — but unlike external it stays fully
    # owned by the server runner (the scheduler still picks it up).
    HEADLESS = "headless"
    ALL = (INTERNAL, EXTERNAL, HEADLESS)
    # what clients may set; EXTERNAL stays only for rows already stored
    SETTABLE = (INTERNAL, HEADLESS)


def effective_execution(story: Story, project_executor: str | None) -> str:
    """Resolve who runs a story: the story's explicit override wins, else the
    project's executor, else internal.

    Read-time resolution on purpose: toggling a project to external must
    immediately affect already-queued inherit stories. Legacy rows are not
    affected — the v0.7 migration stamped every pre-existing story with a
    concrete "internal", so they behave as explicit overrides and the
    project-level backfill only flips the project default, never a story.
    """
    if story.execution is not None:
        return story.execution
    return project_executor or StoryExecution.INTERNAL


class StoryPriority:
    """Queue priority values; the description of `Story.priority` gives the order."""

    NORMAL = "normal"
    URGENT = "urgent"
    ALL = (NORMAL, URGENT)


class StoryChangeType:
    """What kind of change the story makes: normal work, a pure move or a refactor."""

    NORMAL = "normal"
    MOVE_ONLY = "move_only"
    REFACTOR = "refactor"
    ALL = (NORMAL, MOVE_ONLY, REFACTOR)


class StoryGate:
    """Who may pass a gate: a human, or the machine checks only.

    human — the default: the story parks at the human gate and a person
    approves/rejects (today's behaviour).
    auto — the gate passes without a human ONLY when every machine check is
    green (verify, AI review verdict, path globs, diff size, and "no human
    has ever rejected this story"); any failed check parks the story at the
    human gate with the failed checks named in a note."""

    HUMAN = "human"
    AUTO = "auto"
    ALL = (HUMAN, AUTO)


def effective_gate(story_gate: str | None, project_default: str | None) -> str:
    """Resolve a gate value: the story's explicit value wins, else the
    project's default, else human. Create-time resolution stamps a concrete
    value on every new story, so NULL only survives on legacy rows (which
    the migration stamps to 'human' anyway)."""
    if story_gate in StoryGate.ALL:
        return story_gate
    if project_default in StoryGate.ALL:
        return project_default
    return StoryGate.HUMAN


class StoryKind:
    """What the story delivers, which decides what approval means.

    code — the default; the existing pipeline: spec → AI review → approve →
    coder agent in a worktree → merge.
    info — the spec/document IS the deliverable; approval finishes the story,
    no worktree is ever created.
    prep — the deliverable is child stories; approval finishes the story only
    once at least one child links back via depends_on.
    task — coordinator-only work; no pipeline, closed with complete_story."""

    CODE = "code"
    INFO = "info"
    PREP = "prep"
    TASK = "task"
    ALL = (CODE, INFO, PREP, TASK)


# the diff scope verdicts stored in Story.scope_verdict
SCOPE_IN = "in_scope"
SCOPE_VERDICTS_HUMAN_ONLY = ("out_of_scope", "scope_growth")
SCOPE_VERDICTS = (SCOPE_IN, *SCOPE_VERDICTS_HUMAN_ONLY)


class Story(SQLModel, table=True):
    __tablename__ = "stories"

    id: str = Field(default_factory=new_id, primary_key=True)
    title: str = Field(max_length=200)
    description: str = Field(default="")
    acceptance: str = Field(default="", description="Acceptance criteria")
    status: str = Field(default=StoryStatus.BACKLOG, index=True)
    landed_sha: str | None = Field(
        default=None, description="Commit on main recorded when the merge was reported done"
    )
    live_at: datetime | None = Field(
        default=None, description="Set while production runs landed_sha (a mark, not a status)"
    )
    live_version: str | None = Field(default=None, description="Running tag when live_at was set")
    live_when: str | None = Field(
        default=None, max_length=300, description="What must be switched before the story counts"
    )
    live_when_state: str | None = Field(default=None, description="shadow | off | live")
    live_when_since: datetime | None = Field(default=None)
    live_when_by: date | None = Field(
        default=None, description="Date by which the coordinator decides on the switch"
    )
    ask_dropped_at: datetime | None = Field(default=None)
    ask_dropped_reason: str | None = Field(default=None, max_length=300)
    merged: bool | None = Field(
        default=None,
        description=(
            "Set by finish.py only: true = git proof, false = closed as no code "
            "or proof refused, null = not checked"
        ),
    )
    merged_sha: str | None = None
    merged_branch: str | None = None
    approved_sha: str | None = Field(
        default=None, description="Story branch head at the code gate approve"
    )
    no_code_reason: str | None = None
    discard_reason: str | None = Field(
        default=None, description="Reason of the newest discard record (discards.py)"
    )
    project_id: str | None = Field(default=None, index=True)
    epic_id: str | None = Field(default=None, index=True)
    promote_of_epic: str | None = Field(
        default=None, index=True, description="prototype epic this promote story files for"
    )
    depends_on: str = Field(
        default="[]", description="JSON list of story ids this story waits on"
    )
    refs: str | None = Field(
        default="[]",
        description=(
            "JSON list of read-only refs: <project>:<path> or story:<id>; "
            "unblocks:<id> is a link, not a file"
        ),
    )
    repo_pins: str | None = Field(
        default="{}",
        description="JSON {repo name: sha} pinned by the first stage of a repo:<name> ref",
    )
    model: str | None = Field(
        default=None, description="Canonical model id; stamped when skill routing resolves"
    )
    skill: str | None = Field(default=None, description="Requested skill tier (low|medium|high)")
    queued_at: datetime | None = Field(
        default=None,
        description="When the story last entered queued; fairness clock for the scheduler",
    )
    startable_since: datetime | None = Field(
        default=None,
        description="Since when the story could be picked up without having started; "
        "the start wait limit counts from here",
    )
    resumed_turn: datetime | None = Field(
        default=None,
        description="Turn of a story that was in flight at a restart; it goes before "
        "stories that have not started",
    )
    priority: str = Field(
        default=StoryPriority.NORMAL,
        sa_column_kwargs={"server_default": StoryPriority.NORMAL},
        description="normal (default) | urgent. "
        "Queued stories are picked up in this order: in flight at a restart, past the start "
        "wait limit (startable for SLOT_WAIT_LIMIT_S, one hour, without starting), other "
        "urgent, other normal; within the first two groups urgent goes first.",
    )
    change_type: str = Field(
        default=StoryChangeType.NORMAL,
        sa_column_kwargs={"server_default": StoryChangeType.NORMAL},
        description="normal | move_only | refactor",
    )
    created_by: str = Field(default="local", description="Client identity; tokens in phase 3")
    filed_by: str | None = Field(default=None, description="Who filed the story (free text)")
    schedule_id: str | None = Field(
        default=None, index=True, description="The schedule that filed this story"
    )
    tier: int | None = Field(default=None, description="1|2|3; NULL on legacy rows")
    tier_reason: str | None = Field(default=None, description="Why the story has this tier")
    tier_decided_by: str | None = Field(default=None, description="Who decided a tier-2 story")
    proposal_grows: str | None = Field(default=None, description="Proposal: what grows")
    proposal_why: str | None = Field(default=None, description="Proposal: why it grows")
    proposal_unlocks: str | None = Field(
        default=None, description="Proposal: JSON list of story ids it unlocks"
    )
    execution: str | None = Field(
        default=None,
        index=True,
        description="internal = server runner; external = claimed by an outside "
        "agent. NULL = inherit Project.executor (see effective_execution); "
        "claiming materializes it to 'external'.",
    )
    # Gate mode per story: 'human' (default, the operator approves) or
    # 'auto' (machine checks only — see StoryGate). Nullable like execution:
    # legacy DBs get the column via ALTER TABLE and the migration stamps
    # 'human'; new stories are stamped at create from the project default.
    gate_spec: str | None = Field(
        default=None,
        description="Spec gate mode: human (default) or auto "
        "(machine-checked; any failed check parks the story at the gate)",
    )
    gate_code: str | None = Field(
        default=None,
        description="Code gate mode: human (default) or auto "
        "(machine-checked; any failed check parks the story at the gate)",
    )
    # Set by POST /reject at EITHER gate and never cleared again: a story a
    # human rejected can never pass an auto gate later — the machine checks
    # include "no human rejection on this story".
    human_rejected: bool = Field(
        default=False,
        sa_column_kwargs={"server_default": "0"},
        description="True once a human rejected this story at any gate; "
        "permanently disables both auto gates",
    )

    kind: str = Field(
        default=StoryKind.CODE,
        description="code = full pipeline (worktree + merge); info = document "
        "deliverable, approval finishes it; prep = child stories, approval "
        "finishes it once a child links via depends_on",
    )
    assignee: str | None = Field(default=None, max_length=100)
    due: date | None = Field(default=None)
    parent_story_id: str | None = Field(default=None, index=True)
    claimed_by: str | None = Field(
        default=None,
        max_length=100,
        description="Self-declared identity of the external agent holding the claim",
    )
    claimed_at: datetime | None = Field(
        default=None, description="When the external agent claimed the story"
    )
    spec: str | None = Field(default=None, description="Generated implementation spec (markdown)")
    spec_version: int = Field(default=0)
    spec_rejects: int = Field(
        default=0,
        sa_column_kwargs={"server_default": "0"},
        description=(
            "Consecutive AI-review rejections of the spec since the last "
            "approval (AI or human); reaching spec_reject_limit parks the story "
            "at the human gate instead of re-queueing it"
        ),
    )
    spec_history: str | None = Field(
        default=None,
        description=(
            "JSON list of {version, verdict, reason, timestamp}: the verdict "
            "history of every generated spec version"
        ),
    )
    base_ref: str | None = Field(
        default=None, description="Worktree base commit once execution started"
    )
    post_merge_state: str | None = Field(
        default=None,
        description="Post-merge check mark: NULL | 'pending' | 'red'",
    )
    code_reject_head: str | None = Field(
        default=None,
        description=(
            "Branch head recorded when a human rejected at the CODE gate; the "
            "next coder round must land at least one non-merge commit after "
            "it or the story parks at the human gate"
        ),
    )
    verify_result: str | None = Field(
        default=None,
        description="JSON: {passed, command, attempts, output} from the verify stage",
    )
    # Per-story tool-call budget for the coder run; None = inherit the app's
    # `tools_max_calls` setting. Nullable on purpose: legacy DBs get the
    # column via ALTER TABLE and read as "no override".
    max_tool_calls: int | None = Field(
        default=None,
        ge=1,
        le=160,
        description=(
            "Per-run tool-call budget overriding the app setting for this "
            "story's coder (big stories need more rounds); None = inherit "
            "the app default"
        ),
    )
    # The spec writer's proposed budget (FUBALA_BUDGET line); applied on a
    # spec-gate approve without an explicit value, only to an empty budget.
    proposed_max_tool_calls: int | None = Field(
        default=None,
        description="Coder tool budget proposed by the spec writer; None = no proposal",
    )
    proposed_max_tool_calls_reason: str | None = Field(
        default=None, description="The spec writer's one-line reason for the proposed budget"
    )
    evidence: str | None = Field(
        default=None,
        description=(
            "JSON: {code_diff, verify, summary} submitted by an external "
            "executor; latest submission wins"
        ),
    )
    ai_review: str | None = Field(default=None, description="Latest AI reviewer output (markdown)")
    coder_note: str | None = Field(
        default=None,
        description="The coder's final completion text from the newest headless round "
        "(empty string = the coder wrote nothing)",
    )
    ai_verdict: str | None = Field(default=None, description="approved | rejected | incomplete")
    scope_verdict: str | None = Field(
        default=None, description="Diff scope verdict: in_scope | out_of_scope | scope_growth"
    )
    scope_verdict_reason: str | None = Field(
        default=None, description="Reason of the diff scope verdict (cut to 2000 chars)"
    )
    scope_verdict_at: datetime | None = Field(
        default=None, description="When the code review stored the diff scope verdict"
    )
    approved_by: str | None = None
    error: str | None = None
    fail_kind: str | None = Field(
        default=None,
        description=(
            "'deliberate' when the session ended the run on purpose, "
            "'headless_crash' when the coder CLI exited non-zero unexplained; else null"
        ),
    )
    waiting_on: str | None = Field(
        default=None, description="Who the story waits on (owner or a coordinator name)"
    )
    waiting_question: str | None = Field(
        default=None, description="One-line question the story waits on"
    )
    waiting_since: datetime | None = Field(
        default=None, description="When waiting_on was set"
    )
    wait_reason: str | None = Field(
        default=None, description="One-line reason the story is in the waiting queue"
    )
    wait_until: datetime | None = Field(
        default=None, description="UTC date and time the waiting story comes back"
    )
    wait_then: str | None = Field(
        default=None, description="Status it returns to: queued or backlog"
    )
    asked_by: str | None = Field(default=None, max_length=100)
    asked_at: date | None = Field(default=None)
    asked_words: str | None = Field(default=None, max_length=500)
    done_when: str | None = Field(default=None, max_length=300)
    fulfilled_at: datetime | None = Field(default=None)
    fulfilled_note: str | None = Field(default=None, max_length=300)
    # nullable (NULL reads as 0) so rows inserted without it stay valid
    deliberate_fail_count: int | None = Field(
        default=0, description="How many deliberate fails this story has had"
    )
    last_fail_tokens: int | None = Field(
        default=None, description="Tokens spent by the last deliberate-fail run"
    )
    # ---- push+PR delivery (landing) ------------------------------------
    # Stamped at approve, read by the land poller on every restart. All
    # nullable: legacy rows never read as landing.
    pr_url: str | None = Field(
        default=None,
        description="HTML URL of the pull request opened for this story",
    )
    pr_index: int | None = Field(
        default=None,
        description="Gitea PR number; the poller's key for get_pull/update_branch",
    )
    pushed_sha: str | None = Field(
        default=None,
        description="Branch head pushed to the remote at approve time",
    )
    land_state: str | None = Field(
        default=None,
        description=(
            "Poller bookkeeping while landing: last observed PR state "
            "(e.g. 'merge_conflict:<n>') so a second consecutive observation "
            "can be told apart from a transient one"
        ),
    )
    # merge train: the batch this story rides in (null = not on a train).
    # Nullable so legacy rows never read as train members.
    train_batch_id: str | None = Field(
        default=None,
        description="Train batch this story was batched into (push delivery only)",
    )
    # land ordering: the base head the last re-land was judged against and
    # how many re-lands another merge caused (budget evidence, see runner)
    land_base_sha: str | None = Field(
        default=None,
        description="Base branch head seen at this story's last re-land",
    )
    land_other_merges: int | None = Field(
        default=None,
        description="Re-lands caused by another merge moving the base (not budgeted)",
    )
    consumer_story_id: str | None = Field(
        default=None,
        description="Story that uses the capability this story provides (any project)",
    )
    no_consumer_reason: str | None = Field(
        default=None,
        max_length=300,
        description="Why a story that provides a capability has no consumer yet",
    )
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class PostMergeRun(SQLModel, table=True):
    """One post-merge check run against a project's main head."""

    __tablename__ = "post_merge_runs"

    id: str = Field(default_factory=new_id, primary_key=True)
    project_id: str = Field(foreign_key="projects.id", index=True)
    head_sha: str
    status: str  # running | green | red | interrupted
    exit_code: int | None = Field(default=None)
    started_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = Field(default=None)
    output_tail: str | None = Field(default=None)


class TrainBatchState:
    """Lifecycle of a merge-train batch.

    forming — members are joining, no branch/PR yet (the window is ticking)
    open    — flushed: branch train/<id> pushed, ONE pull request open
    merged  — the batch PR merged; members were judged on main
    red     — terminal for this row: red twice, and its members were split
              into child batches (or bounced, when it held a single story)"""

    FORMING = "forming"
    OPEN = "open"
    MERGED = "merged"
    RED = "red"

    ALL = (FORMING, OPEN, MERGED, RED)


class TrainBatch(SQLModel, table=True):
    """One merge-train batch: N gate-approved stories, one branch, one PR."""

    __tablename__ = "train_batches"

    id: str = Field(default_factory=new_id, primary_key=True)
    project_id: str = Field(foreign_key="projects.id", index=True)
    state: str = Field(
        default=TrainBatchState.FORMING,
        description="forming | open | merged | red",
    )
    # member story ids as a JSON list, in gate-approval order. A snapshot on
    # purpose: the split during a bisect must not be re-ordered by reads.
    story_ids: str = Field(default="[]", description="JSON list of member story ids")
    target_branch: str | None = Field(default=None)
    pr_index: int | None = Field(
        default=None, description="Gitea PR number of the batch pull request"
    )
    pr_url: str | None = Field(
        default=None, description="HTML URL of the batch pull request"
    )
    head_sha: str | None = Field(
        default=None,
        description=(
            "The batch branch head CI is judged on. Refreshed from the remote "
            "before every verdict so statuses on a moved head never count."
        ),
    )
    base_sha: str | None = Field(
        default=None,
        description=(
            "origin/<base> at flush time. The done gate bounces a member whose "
            "pushed_sha is already an ancestor of it: the branch added nothing "
            "of its own, so the merged batch carries no story work for it."
        ),
    )
    ci_status: str | None = Field(
        default=None,
        description=(
            "Last combined CI status read on the batch head (pending | success "
            "| failure). 'pending' from flush/re-run until a verdict is read; "
            "the scheduler holds new work while it is pending (train_ci_hold)."
        ),
    )
    parent_batch_id: str | None = Field(
        default=None,
        description="Set on the children of a bisected (red) batch",
    )
    red_runs: int = Field(
        default=0,
        description=(
            "Confirmed reds on the stored head (a flake re-run is consumed by "
            "the first one); 2 means the batch is bisected"
        ),
    )
    not_before: datetime | None = Field(
        default=None,
        description=(
            "A replacement batch (bisect child, infra retry) does not flush "
            "before this moment; it also ignores the window and quiet checks"
        ),
    )
    infra_retries: int = Field(
        default=0,
        description="CI pod timeouts this batch lineage was retried after",
    )
    error: str | None = Field(
        default=None,
        description="Why the batch went red without a PR",
    )
    failed_tests: str | None = Field(
        default=None,
        description="JSON list of failing pytest test ids from the CI log",
    )
    created_at: datetime = Field(default_factory=utcnow)
    state_changed_at: datetime | None = Field(
        default=None,
        description="When `state` last changed; NULL (legacy rows) reads as created_at",
    )


class StoryNote(SQLModel, table=True):
    __tablename__ = "story_notes"

    id: int | None = Field(default=None, primary_key=True)
    story_id: str = Field(foreign_key="stories.id", index=True)
    body: str = Field(description="Append-only, secret-redacted work-log text")
    author: str = Field(default="local", max_length=100)
    created_at: datetime = Field(default_factory=utcnow)


class Provider(SQLModel, table=True):
    __tablename__ = "providers"

    id: str = Field(primary_key=True, description="Slug; becomes the model-id prefix")
    display_name: str
    kind: str = Field(description="litellm | openai_compatible | claude_code | echo")
    litellm_prefix: str | None = None
    base_url: str | None = None
    env_key: str | None = Field(default=None, description="Env var read as key fallback")
    api_key: str | None = Field(default=None, description="Key stored in DB (local tool tradeoff)")
    protected: bool = Field(default=False, description="Protected rows cannot be deleted")
    enabled: bool = Field(default=True)
    # IANA zone the provider states usage-limit reset times in (NULL = the
    # zone default: Asia/Shanghai for zai*, else UTC — registry.limit_reset_zone)
    limit_reset_tz: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class ProviderModel(SQLModel, table=True):
    __tablename__ = "provider_models"

    id: int | None = Field(default=None, primary_key=True)
    provider_id: str = Field(foreign_key="providers.id", index=True)
    model_id: str = Field(description="Provider-local model id; may contain slashes")
    skill: str = Field(default="medium", description="low | medium | high")
    cost: str = Field(default="medium", description="low | medium | high")
    enabled: bool = Field(default=True)


# epic statuses that count as closed: a new story in such an epic is at least tier 2
CLOSED_EPIC_STATUSES = ("done", "archived")


def effective_tier(tier: int, coordinator: str | None) -> int:
    """Tier 2 needs a project coordinator; without one it becomes tier 3."""
    if tier == 2 and not (coordinator or "").strip():
        return 3
    return tier


class Epic(SQLModel, table=True):
    __tablename__ = "epics"

    id: str = Field(default_factory=new_id, primary_key=True)
    title: str = Field(max_length=200)
    description: str = Field(default="")
    status: str = Field(default="open")  # open | done | archived
    goal: str = Field(default="")
    in_scope: str = Field(default="")
    out_of_scope: str = Field(default="")
    done_criterion: str = Field(default="")
    # planned | active while open, NULL otherwise
    state: str | None = Field(default=None)
    is_maintenance: bool = Field(default=False)
    # prototype branch ("proto/..."); NULL = the epic lands on the default branch
    target_branch: str | None = Field(default=None)
    # scoped verify command for stories in a prototype epic (target_branch set)
    verify_command: str | None = Field(default=None)
    asked_by: str | None = Field(default=None, max_length=100)
    asked_at: date | None = Field(default=None)
    asked_words: str | None = Field(default=None, max_length=500)
    done_when: str | None = Field(default=None, max_length=300)
    fulfilled_at: datetime | None = Field(default=None)
    fulfilled_note: str | None = Field(default=None, max_length=300)
    ask_dropped_at: datetime | None = Field(default=None)
    ask_dropped_reason: str | None = Field(default=None, max_length=300)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


def planned_epic_blocks_queue(story: Story, epic: Epic | None) -> bool:
    """True when an open, planned, non-maintenance epic blocks queueing a non-urgent story."""
    return (
        epic is not None
        and bool(story.epic_id)
        and story.priority != StoryPriority.URGENT
        and epic.status == "open"
        and epic.state == "planned"
        and not epic.is_maintenance
    )


def epic_counts_ready_to_close(status_counts: Mapping[str, int]) -> bool:
    """True when an epic has non-superseded stories and all of them are done."""
    non_superseded = sum(n for k, n in status_counts.items() if k != StoryStatus.SUPERSEDED)
    return non_superseded > 0 and non_superseded == status_counts.get(StoryStatus.DONE, 0)


class EpicProject(SQLModel, table=True):
    """Links an epic to a project it has stories in, with a per-project rank."""

    __tablename__ = "epic_projects"
    __table_args__ = (UniqueConstraint("epic_id", "project_id"),)

    id: int | None = Field(default=None, primary_key=True)
    epic_id: str = Field(index=True)
    project_id: str = Field(index=True)
    rank: int | None = Field(default=None)


class EpicEvent(SQLModel, table=True):
    """An epic write; no FK so the events survive the epic's delete."""

    __tablename__ = "epic_events"

    id: int | None = Field(default=None, primary_key=True)
    epic_id: str = Field(index=True)
    kind: str = Field(description="created | updated | deleted")
    data: str = Field(default="", description="JSON payload")
    created_at: datetime = Field(default_factory=utcnow)


class ProjectDelivery:
    """How approving code in a project lands the changes.

    merge — the story branch is merged into the project root checkout (the
    original behavior); push — the branch is pushed to the remote and an
    optional pull request is opened there."""

    MERGE = "merge"
    PUSH = "push"
    ALL = (MERGE, PUSH)


DEFAULT_ACTIVE_LIMIT = 2


class Project(SQLModel, table=True):
    __tablename__ = "projects"

    id: str = Field(default_factory=new_id, primary_key=True)
    name: str = Field(max_length=120)
    root: str = Field(description="Absolute path to the project directory")
    extra_paths: str = Field(
        default="[]", description="JSON list of additional allowed absolute paths"
    )
    live_namespaces: str | None = Field(
        default=None, description="JSON list of namespaces read for running images (NULL = [])"
    )
    live_grace_h: int = Field(default=24, sa_column_kwargs={"server_default": "24"})
    live_check: str | None = Field(
        default=None,
        description="JSON {checked_at, repos: {<repo>: {status, reason, running_commits, "
        "running_image}}} written by the live sweep",
    )
    verify_command: str | None = Field(
        default=None,
        description="Verify command override for this project's stories (empty = app default)",
    )
    # The project's test command for the coder's `run_tests` tool. Unlike
    # verify_command there is NO app-wide default: unset -> the tool is not
    # exposed at all. The Python version lives INSIDE the command
    # (`uv run --python 3.15 ... pytest -q`) — one source of truth.
    test_command: str | None = Field(
        default=None,
        description="Test command the coder may run via the run_tests tool "
        "(empty = the tool is not exposed)",
    )
    # Post-merge check settings. NULL or blank command = off; there is NO
    # fallback to verify_command. NULL on-red reads as "alert".
    post_merge_command: str | None = Field(default=None)
    post_merge_on_red: str | None = Field(default=None)
    # Set by a red post-merge run with on_red "pause_landing", cleared by a
    # green one; NULL reads as not paused.
    landing_paused: bool | None = Field(default=None)
    landing_pause_reason: str | None = Field(default=None)
    landing_paused_at: datetime | None = Field(default=None)
    landing_pause_head: str | None = Field(default=None)
    # Epic priority settings: NULL active_limit reads as
    # DEFAULT_ACTIVE_LIMIT (see effective_active_limit), NULL
    # maintenance_rank as 0.
    active_limit: int | None = Field(default=None)
    maintenance_rank: int | None = Field(default=None)
    enabled: bool = Field(default=True)
    # Which forge hosts the project's PRs: NULL or "gitea" = Gitea. Nothing
    # writes it yet; legacy rows stay NULL.
    forge: str | None = Field(default=None)
    # per-project land lock: the story between update_branch and merge.
    # Row state so a restart keeps the order; see runner._land_turn.
    land_lock_story_id: str | None = Field(default=None)
    land_lock_at: datetime | None = Field(default=None)
    # Nullable on purpose: legacy DBs get the column via ALTER TABLE (NULL
    # until the backfill below stamps a concrete value), and the v0.10
    # backfill only flips projects that already own external stories. Every
    # read path resolves NULL through `or StoryExecution.INTERNAL`.
    executor: str | None = Field(
        default=StoryExecution.INTERNAL,
        description="Who runs this project's stories by default: the internal "
        'runner ("internal") or an outside agent ("external"). Stories may '
        "override per-story via Story.execution.",
    )
    # Nullable like executor: legacy DBs get the column via ALTER TABLE (NULL
    # until the backfill stamps 'merge'); read paths resolve NULL as "merge".
    delivery: str | None = Field(
        default=ProjectDelivery.MERGE,
        description="How approval lands code: 'merge' into the root checkout, "
        "or 'push' the story branch to the remote",
    )
    # Pull-request settings — all four set => approving also opens a PR.
    # pr_token_file is a PATH (the token itself never enters the DB).
    pr_api_base: str | None = Field(
        default=None,
        description="Gitea API base URL, e.g. https://git.example.com",
    )
    pr_web_base: str | None = Field(
        default=None,
        description="Optional public Gitea URL used for stored PR links, "
        "e.g. https://git.example.com; API calls still use pr_api_base",
    )
    pr_repo: str | None = Field(
        default=None,
        description="Gitea 'owner/name' repo to open the pull request in",
    )
    pr_base_branch: str | None = Field(
        default=None,
        description="Branch the pull request targets (e.g. main)",
    )
    pr_token_file: str | None = Field(
        default=None,
        description="Path to a file holding the Gitea API token (read at use)",
    )
    # ---- auto gates (per-project defaults + the checks' inputs) ---------
    # Nullable + backfilled to 'human' like executor above.
    default_gate_spec: str | None = Field(
        default=StoryGate.HUMAN,
        description="Gate mode new stories in this project start with "
        "(human | auto) at the SPEC gate",
    )
    default_gate_code: str | None = Field(
        default=StoryGate.HUMAN,
        description="Gate mode new stories in this project start with "
        "(human | auto) at the CODE gate",
    )
    # Comma-separated glob list: an auto code gate refuses to land a diff
    # touching any of these (empty = no protection).
    protected_globs: str = Field(
        default="", description="Comma-separated globs the auto code gate never touches"
    )
    frozen_globs: str = Field(
        default="", description="Comma-separated globs no gate may ever touch"
    )
    # JSON list of {"glob","command"}: land-conflict files matching a glob are
    # regenerated by the command on the merged tree instead of hand-merged.
    regenerate_on_conflict: str = Field(
        default="[]", description="JSON list of {glob, command} regenerate rules"
    )
    # Hard cap on the diff an auto code gate may land (added+removed lines
    # vs base_ref); 0 disables the cap.
    auto_max_diff_lines: int = Field(
        default=400,
        ge=0,
        description="Max added+removed diff lines an auto code gate may land (0 = no cap)",
    )
    # ---- merge train ----------------------------------------------------
    # Nullable like delivery: legacy DBs get the columns via ALTER TABLE and
    # the backfill below stamps off/300/6. Train ON requires push delivery
    # with the full pr_* wiring (enforced at project patch time).
    merge_train: bool | None = Field(
        default=False,
        description="Batch gate-approved stories into one batch PR per window",
    )
    land_job: bool | None = Field(
        default=True,
        description="false = the repo has no CI land job; Fubala merges a green, "
        "up-to-date PR at once (Gitea only)",
    )
    train_window_s: int | None = Field(
        default=300,
        ge=1,
        description="Seconds a forming batch waits for more members before flushing",
    )
    train_max: int | None = Field(
        default=6,
        ge=1,
        description="Members at which a forming batch flushes immediately",
    )
    # NULL means weight 1 and no slot cap
    weight: int | None = Field(
        default=None, ge=1, description="Fair-share weight (NULL reads as 1)"
    )
    max_slots: int | None = Field(
        default=None, ge=1, description="Cap on concurrent slots (NULL = no cap)"
    )
    # operator pause of the train's forming flush (joining and judging go on)
    train_paused: bool | None = Field(
        default=False, description="Operator pause: forming batches do not flush"
    )
    train_paused_by: str | None = Field(default=None)
    train_pause_reason: str | None = Field(default=None)
    train_paused_at: datetime | None = Field(default=None)
    # ---- project brief ----------------------------------------------------
    # Nullable like the train columns: legacy DBs get them via ALTER TABLE and
    # read paths resolve NULL as 8000 / off.
    brief_token_budget: int | None = Field(
        default=8000,
        ge=1,
        description="Approximate token budget for the project brief",
    )
    memory_in_prompts: bool | None = Field(
        default=None,
        description="give the spec writer, coder and code reviewer memory facts; NULL = off",
    )
    brief_in_spec_prompt: bool | None = Field(
        default=False,
        description="Send the brief's Owner rules and Non-goals to the spec writer",
    )
    # NULL = off. On: CLI sessions get a code-review-graph MCP server for the
    # story workspace and every code review gets an impact report.
    code_graph_enabled: bool | None = Field(
        default=None,
        description="code-review-graph for this project's stories (NULL = off)",
    )
    # Free text naming who coordinates this project (an agent or session);
    # NULL = not set. Never a token.
    coordinator: str | None = Field(
        default=None,
        description="Who coordinates this project (free text; NULL = not set)",
    )
    primary_repo_id: str | None = Field(default=None, foreign_key="repos.id")
    # Review cadence: landed first-parent commits between reviews (0 = off;
    # only a human may turn it off or raise it). The baseline is the head
    # stamped when the setting was first enabled.
    review_every: int = Field(default=15, sa_column_kwargs={"server_default": "15"})
    review_baseline_sha: str | None = Field(default=None)
    review_methods: str | None = Field(
        default=None,
        description="JSON object of review methods ({method: {enabled, thresholds}}); "
        "NULL = the defaults (review_methods.DEFAULTS)",
    )
    extra_repo_ids: str | None = Field(
        default="[]",
        description="JSON list of Repo ids staged read-only for every story",
    )

    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


def effective_active_limit(project: Project | None) -> int:
    if project is None or project.active_limit is None:
        return DEFAULT_ACTIVE_LIMIT
    return project.active_limit


class RepoCredKind:
    NONE = "none"
    TOKEN = "token"
    SSH = "ssh"


class RepoStatus:
    ACTIVE = "active"
    CREDENTIALS_UNREADABLE = "credentials_unreadable"
    DEFAULT_BRANCH_MISSING = "default_branch_missing"


class Repo(SQLModel, table=True):
    __tablename__ = "repos"

    id: str = Field(default_factory=new_id, primary_key=True, description="Hex uuid")
    name: str = Field(unique=True, index=True)
    clone_url: str
    default_branch: str = Field(default="main")
    write_allowed: bool = Field(default=False)
    path_filter: str = Field(default="[]", description="JSON list of globs")
    cred_kind: str = Field(default=RepoCredKind.NONE)
    # Fernet ciphertext (app/secretbox.py); never serialized
    cred_blob: str | None = Field(default=None, exclude=True, repr=False)
    status: str = Field(default=RepoStatus.ACTIVE)
    # Backfilled primary repos only: the project's checkout on this host
    local_path: str | None = Field(default=None)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class Build(SQLModel, table=True):
    """One pushed image per (repo, tag), reported by the build workflow."""

    __tablename__ = "builds"
    __table_args__ = (UniqueConstraint("repo", "tag"),)

    id: int | None = Field(default=None, primary_key=True)
    project_id: str = Field(foreign_key="projects.id")
    repo: str = Field(index=True, description="Fubala Repo.name")
    commit_sha: str
    image: str
    tag: str
    built_at: datetime
    received_at: datetime = Field(default_factory=utcnow)


class ReviewCycle(SQLModel, table=True):
    """One review window of a project: from_sha..to_sha, open until done."""

    __tablename__ = "review_cycles"
    # only one open cycle per project (partial unique index)
    __table_args__ = (
        Index(
            "uq_review_cycles_one_open",
            "project_id",
            unique=True,
            sqlite_where=text("status = 'open'"),
            postgresql_where=text("status = 'open'"),
        ),
    )

    id: str = Field(default_factory=new_id, primary_key=True)
    project_id: str = Field(foreign_key="projects.id", index=True)
    from_sha: str
    to_sha: str
    review_story_id: str | None = Field(default=None)
    status: str = Field(default="open", description="open | done | abandoned")
    postponed_at: datetime | None = Field(default=None)
    postponed_by: str | None = Field(default=None)
    postpone_reason: str | None = Field(default=None)
    opened_at: datetime = Field(default_factory=utcnow)
    completed_at: datetime | None = Field(default=None)


class Schedule(SQLModel, table=True):
    """A cron-driven story template: each cron match files one urgent story."""

    __tablename__ = "schedules"

    id: str = Field(default_factory=new_id, primary_key=True)
    name: str = Field(max_length=100)
    project_id: str = Field(index=True)
    cron: str = Field(description="5-field cron expression, in `timezone`")
    timezone: str = Field(default="UTC")
    title: str = Field(max_length=200)
    description: str = Field(default="")
    acceptance: str = Field(default="")
    kind: str = Field(default=StoryKind.CODE)
    enabled: bool = Field(default=True)
    anchor_at: datetime = Field(
        default_factory=utcnow, description="UTC; the next firing is the first match after it"
    )
    input_block: str | None = Field(
        default=None,
        description='JSON {"kind": "open_pull_requests", "head_prefix": ...}; NULL = no input',
    )
    # stamped on every story the schedule files; the runner's auto-gate
    # checks still decide each story
    gate_spec: str = Field(default=StoryGate.HUMAN)
    gate_code: str = Field(default=StoryGate.HUMAN)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class ScheduleFiring(SQLModel, table=True):
    """One cron match of a schedule: a filed story, a recorded skip, or a
    failed firing (the forge input could not be fetched)."""

    __tablename__ = "schedule_firings"

    id: str = Field(default_factory=new_id, primary_key=True)
    schedule_id: str = Field(index=True)
    fired_at: datetime = Field(default_factory=utcnow)
    outcome: str = Field(description="filed | skipped | failed")
    story_id: str | None = Field(default=None)
    reason: str | None = Field(default=None)


class ProjectBriefVersion(SQLModel, table=True):
    """One saved version of a project's Markdown brief (append-only).

    The current brief is the row with the highest version; Project keeps no
    copy, so the two can never drift apart. The unique constraint is what
    refuses a concurrent writer that read the same base version."""

    __tablename__ = "project_brief_versions"
    __table_args__ = (UniqueConstraint("project_id", "version"),)

    id: int | None = Field(default=None, primary_key=True)
    project_id: str = Field(index=True)
    version: int
    body: str = Field(default="")
    author: str = Field(default="")
    created_at: datetime = Field(default_factory=utcnow)


class ProjectScopeVersion(SQLModel, table=True):
    """One saved version of a project's scope (append-only, human-written).

    Same shape as ProjectBriefVersion: the current scope is the row with the
    highest version and the unique constraint refuses a stale writer."""

    __tablename__ = "project_scope_versions"
    __table_args__ = (UniqueConstraint("project_id", "version"),)

    id: int | None = Field(default=None, primary_key=True)
    project_id: str = Field(index=True)
    version: int
    in_scope: str = Field(default="")
    out_of_scope: str = Field(default="")
    boundaries: str = Field(default="")
    author: str = Field(default="")
    created_at: datetime = Field(default_factory=utcnow)


class AppSetting(SQLModel, table=True):
    __tablename__ = "app_settings"

    key: str = Field(primary_key=True)
    value: str = Field(description="JSON blob of the settings it stores")


class HumanToken(SQLModel, table=True):
    __tablename__ = "human_tokens"

    id: int | None = Field(default=None, primary_key=True)
    label: str
    token_hash: str = Field(unique=True, description="sha256 hex of the token")
    hint: str = Field(description="last 4 characters of the token")
    created_at: datetime = Field(default_factory=utcnow)
    revoked_at: datetime | None = None


class DiscardRecord(SQLModel, table=True):
    """Unmerged story code that was thrown away. No foreign keys, so the record
    outlives its story and project; nothing deletes or expires rows."""

    __tablename__ = "discard_records"

    id: int | None = Field(default=None, primary_key=True)
    story_id: str = Field(index=True)
    story_title: str = ""
    project_id: str | None = None
    action: str
    reason: str
    by: str = ""
    actor_role: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    branch: str
    commit: str
    commit_count: int = 0
    file_count: int = 0
    lines_added: int = 0
    lines_removed: int = 0
    replaced_by: str | None = None
    tree_hash: str = ""
    diff: bytes = Field(default=b"", sa_type=LargeBinary)


class StoryEvent(SQLModel, table=True):
    __tablename__ = "story_events"

    id: int | None = Field(default=None, primary_key=True)
    story_id: str = Field(foreign_key="stories.id", index=True)
    kind: str = Field(
        description="created | status | spec | error | note | verify | round | "
        "tool_call | tool_result"
    )
    data: str = Field(default="", description="JSON payload")
    created_at: datetime = Field(default_factory=utcnow)


@event.listens_for(TrainBatch, "before_insert")
def _stamp_batch_state_insert(mapper, connection, batch: TrainBatch) -> None:
    if batch.state_changed_at is None:
        batch.state_changed_at = utcnow()


@event.listens_for(TrainBatch, "before_update")
def _stamp_batch_state_change(mapper, connection, batch: TrainBatch) -> None:
    if sa_inspect(batch).attrs.state.history.has_changes():
        batch.state_changed_at = utcnow()


@event.listens_for(Story, "before_update")
def _clear_fail_kind(mapper, connection, story: Story) -> None:
    """fail_kind only describes a story that sits in `failed`: any ORM update
    that moves it elsewhere (retry, requeue, _finish) drops it. The count stays."""
    if story.status != "failed" and story.fail_kind is not None:
        story.fail_kind = None


@event.listens_for(Story, "before_update")
def _clear_startable_since(mapper, connection, story: Story) -> None:
    """The start clock and the restart turn survive only the statuses of a
    pickup: park, unqueue, fail and the human gates drop them."""
    if (
        story.status
        not in (
            StoryStatus.QUEUED,
            StoryStatus.IN_PROGRESS,
            StoryStatus.EXECUTING,
            StoryStatus.AI_REVIEW,
        )
        and sa_inspect(story).attrs.status.history.has_changes()
    ):
        story.startable_since = None
        story.resumed_turn = None


@event.listens_for(Story, "before_update")
def _clear_waiting(mapper, connection, story: Story) -> None:
    """waiting_* belongs to the status the story was in: any status change drops it."""
    if sa_inspect(story).attrs.status.history.has_changes():
        story.waiting_on = None
        story.waiting_question = None
        story.waiting_since = None


@event.listens_for(Story, "before_update")
def _clear_wait(mapper, connection, story: Story) -> None:
    """wait_* belongs to the waiting status: any status change away from it drops it."""
    if story.status != StoryStatus.WAITING and sa_inspect(story).attrs.status.history.has_changes():
        story.wait_reason = None
        story.wait_until = None
        story.wait_then = None
