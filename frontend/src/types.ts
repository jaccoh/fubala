/** The reviewer's verdict. `incomplete` = the code review ran out of budget or
 * evidence (timeout, turn cap, no test run or mutation): a human decides. */
export type AiVerdict = "approved" | "rejected" | "incomplete";

export type Tier = "low" | "medium" | "high";

interface ModelInfo {
  id: string;
  row_id: number;
  model_id: string;
  skill: Tier;
  cost: Tier;
  enabled: boolean;
}

export interface ProviderInfo {
  id: string;
  display_name: string;
  kind: string;
  litellm_prefix: string | null;
  base_url: string | null;
  env_key: string | null;
  has_key: boolean;
  key_hint: string | null;
  protected: boolean;
  enabled: boolean;
  /** IANA zone the provider states usage-limit reset times in (null = default). */
  limit_reset_tz: string | null;
  configured: boolean;
  models: ModelInfo[];
}

/** An active provider usage-limit hold (GET /providers/limits): a headless
 * 429/usage-limit answer holds the provider until `until` (UTC ISO string). */
export interface ProviderLimit {
  provider_id: string;
  until: string;
  reason: string;
}

export interface ModelsResponse {
  default_model: string;
  providers: ProviderInfo[];
}

export interface PresetInfo {
  id: string;
  display_name: string;
  kind: string;
  base_url: string | null;
  env_key: string | null;
  models: string[];
}

// ---- stories ---------------------------------------------------------

export type StoryStatus =
  | "unrefined"
  | "proposed"
  | "backlog"
  | "queued"
  | "in_progress"
  | "ai_review"
  | "human_review"
  | "executing"
  | "landing"
  | "done"
  | "failed"
  | "blocked"
  | "waiting"
  | "superseded";

export type StoryExecution = "internal" | "external" | "headless";

/** Who decides at a story gate: a human, or machine checks only. */
export type StoryGate = "human" | "auto";

/** How approving a code story lands the work in this project. */
export type ProjectDelivery = "merge" | "push";
export type PostMergeOnRed = "alert" | "pause_landing";

export interface PostMergeRun {
  head_sha: string;
  status: "running" | "green" | "red" | "interrupted";
  exit_code: number | null;
  started_at: string;
  finished_at: string | null;
  output_tail: string;
  pending_stories: string[];
  red_stories: string[];
}

export type StoryKind = "code" | "info" | "prep" | "task";

/** Where a story stands in the slot pools (in memory on the server):
 *  working = holds a model slot, waiting_tests = queued for or running its
 *  verify, waiting_slot = queued for a model slot. */
export type SlotState = "working" | "waiting_tests" | "waiting_slot";

export type MergedState = "yes" | "no" | "discarded" | "no_code" | "not_checked";

/** The values of the board's merge filter; `unmerged` is all but yes and no_code. */
export const MERGED_FILTERS = [
  "unmerged",
  "yes",
  "no",
  "discarded",
  "no_code",
  "not_checked",
] as const;

export type MergedFilter = (typeof MERGED_FILTERS)[number];

export interface Story {
  id: string;
  title: string;
  // the long texts (HEAVY_KEYS) are absent on list rows and SSE snapshots:
  // only a fetched detail has them
  description?: string;
  acceptance?: string;
  status: StoryStatus;
  live_at?: string | null;
  live_state?: "live" | "shadow" | "off" | "not_live" | "unknown" | null;
  live_version?: string | null;
  live_when?: string | null;
  live_when_state?: "shadow" | "off" | "live" | null;
  live_when_since?: string | null;
  live_when_by?: string | null;
  ask_dropped_at?: string | null;
  ask_dropped_reason?: string | null;
  merged_state?: MergedState | null;
  merged_sha?: string | null;
  merged_branch?: string | null;
  no_code_reason?: string | null;
  discard_reason?: string | null;
  project_id: string | null;
  epic_id: string | null;
  depends_on: string[];
  /** Read-only refs: "<project>:<path>" or "story:<id>". */
  refs?: string[];
  model: string | null;
  skill: string | null;
  created_by: string;
  /** Who filed the story (intake); absent on older snapshots. */
  filed_by?: string | null;
  /** The schedule that filed this story; null or absent for any other story. */
  schedule_id?: string | null;
  /** Scope-growth proposal fields; null on a story filed without one. */
  proposal_grows?: string | null;
  proposal_why?: string | null;
  proposal_unlocks?: string[] | null;
  /** Effective executor (explicit override, else the project's executor, else
   *  internal) — what the board renders and branches on. */
  execution: StoryExecution;
  /** Raw per-story override; null = inherit the project's executor. */
  execution_override: StoryExecution | null;
  /** Who decides at the SPEC gate (after AI review). Stamped at create from
   *  the payload, else the project's default, else "human". */
  gate_spec: StoryGate;
  /** Who decides at the CODE gate (after verify + AI code review). */
  gate_code: StoryGate;
  /** Queue priority; urgent queued stories are picked up ahead of normal ones. */
  priority: "normal" | "urgent";
  /** True once a human rejected this story at any gate; permanently disables
   *  both auto gates. Never cleared by any write path. */
  human_rejected: boolean;
  kind: StoryKind;
  /** Task owner; set on kind "task" stories only. */
  assignee?: string | null;
  /** UTC due date (YYYY-MM-DD) of a task. */
  due?: string | null;
  /** The story a task hangs off, when it has one. */
  parent_story_id?: string | null;
  /** Per-story coder tool budget; null/absent = inherit the app's
   *  tools_max_calls. Optional because SSE snapshots built from story_payload
   *  and hand-built fixtures may omit it — readers must default to null. */
  max_tool_calls?: number | null;
  /** Coder tool budget proposed by the spec writer, with its reason; an
   *  approve without max_tool_calls applies it only to an empty budget. */
  proposed_max_tool_calls?: number | null;
  proposed_max_tool_calls_reason?: string | null;
  claimed_by: string | null;
  claimed_at: string | null;
  spec?: string | null;
  spec_version: number;
  base_ref: string | null;
  promote_of_epic?: string | null;
  verify_result?: VerifyResult | null;
  ai_review?: string | null;
  ai_verdict: AiVerdict | null;
  coder_note?: string | null;
  /** Diff scope verdict of the last code review, with its reason and time. */
  scope_verdict?: "in_scope" | "out_of_scope" | "scope_growth" | null;
  scope_verdict_reason?: string | null;
  scope_verdict_at?: string | null;
  approved_by: string | null;
  error: string | null;
  // why a landing story waits on a lasting unknown git check
  land_wait?: string | null;
  // "deliberate" when a session ended the run on purpose (FUBALA_FAIL block),
  // "headless_crash" when the coder CLI exited non-zero unexplained
  fail_kind: "deliberate" | "headless_crash" | null;
  deliberate_fail_count: number;
  // waiting queue: set only while status is "waiting"
  wait_reason: string | null;
  wait_until: string | null;
  wait_then: "queued" | "backlog" | null;
  last_fail_tokens: number | null;
  // push+PR delivery: set when approval opened a pull request (null until
  // then). landing = waiting for that PR to merge.
  pr_url: string | null;
  pr_index: number | null;
  pushed_sha: string | null;
  created_at: string;
  updated_at: string;
  // Optional: present only on list/detail fetches — SSE snapshots are built
  // from story_payload and may lack them, so every reader must guard null.
  queue_position?: number | null;
  waiting_behind?: number | null;
  /** null when the story is in no slot pool (parked, queued, done, …) */
  slot_state?: SlotState | null;
  /** open coder tool calls, oldest first; list/detail fetches only */
  running_tools?: RunningTool[];
}

/** The long texts the board never keeps in its story list (the server's
 * HEAVY_KEYS); `error` is kept, cut to ERROR_START. */
const HEAVY_KEYS = [
  "description",
  "acceptance",
  "spec",
  "spec_history",
  "verify_result",
  "ai_review",
  "coder_note",
];
const ERROR_START = 300;

/** A story as the list holds it: without the long texts. */
export function lightStory(story: Story): Story {
  const row = Object.fromEntries(
    Object.entries(story).filter(([key]) => !HEAVY_KEYS.includes(key)),
  ) as unknown as Story;
  if (row.error) row.error = row.error.slice(0, ERROR_START);
  return row;
}

/** A coder tool call that has started and not yet finished. */
export interface RunningTool {
  call_id: string;
  name: string;
  args: string;
  started_at: string;
  timeout_s: number;
}

interface VerifyResult {
  /** false for info/prep stories: no verify stage ever ran, so `passed` is
   *  meaningless — check this BEFORE any !passed logic. */
  applicable?: boolean;
  passed: boolean;
  command: string;
  attempts: number;
  exit_code?: number;
  output: string;
  counts?: VerifyCounts | null;
  mismatch?: string | null;
  baseline?: { main_ran: number; flag: string } | null;
  failed_tests?: string[];
  failed_tests_omitted?: number;
  /** the green in-round suite of `ran_at` stood in for this verify run */
  reused?: boolean;
  ran_at?: string | null;
}

export interface VerifyLaneCounts {
  passed?: number;
  failed?: number;
  skipped?: number;
  errors?: number;
  [word: string]: number | undefined;
}

export interface VerifyCounts {
  lanes: VerifyLaneCounts[];
  totals: VerifyLaneCounts;
  ran: number;
}

export interface StoryEvent {
  id: number;
  kind: string;
  data: string;
  created_at: string;
}

/** Budget snapshot emitted at each round start while an agent runs. */
export interface StoryProgress {
  round: number;
  max_rounds: number;
  tool_calls: number;
  max_tool_calls: number | null;
  elapsed_s: number;
  timeout_s: number | null;
  prompt_tokens: number;
  completion_tokens: number;
  phase?: string;
}

/** One relayed headless (Claude Code CLI) stream line, live while the CODE
 * stage runs. `type` mirrors the stream-json event it came from. */
export type HeadlessStreamEvent =
  | { type: "assistant"; text: string }
  | { type: "tool_use"; tool: string; input: string }
  | { type: "tool_result"; status: "ok" | "error"; chars: number; preview?: string };

export type StoryActivityEvent =
  | { kind: "round"; data: StoryProgress }
  | { kind: "tool_call"; data: { name: string; args: string; path?: string; command?: string } }
  | { kind: "tool_result"; data: { status: "ok" | "error" | "truncated"; chars: number; error?: string } }
  | { kind: "headless_stream"; data: HeadlessStreamEvent & { phase?: string; executor?: string } };

export function parseActivityEvent(
  kind: string,
  raw: string | undefined,
): StoryActivityEvent | null {
  if (
    kind !== "round" &&
    kind !== "tool_call" &&
    kind !== "tool_result" &&
    kind !== "headless_stream"
  )
    return null;
  let data: unknown;
  try {
    data = raw ? JSON.parse(raw) : {};
  } catch {
    data = {};
  }
  return { kind, data } as StoryActivityEvent;
}

export interface StoryNote {
  id: number;
  story_id: string;
  body: string;
  author: string;
  created_at: string;
  as_feedback?: boolean;
  seen_by_coder?: boolean;
}

/** How the external executor checked its own work (outcome evidence).
 *  `applicable: false` means no verify stage ever ran (info/prep story) —
 *  check it BEFORE any !passed logic. */
export interface EvidenceVerify {
  applicable?: boolean;
  passed: boolean;
  command: string;
  output: string;
  counts?: VerifyCounts | null;
  mismatch?: string | null;
  baseline?: { main_ran: number; flag: string } | null;
  failed_tests?: string[];
  failed_tests_omitted?: number;
  /** the green in-round suite of `ran_at` stood in for this verify run */
  reused?: boolean;
  ran_at?: string | null;
}

/** Outcome evidence submitted by an external executor for a story. */
interface StoryEvidence {
  code_diff: string;
  verify: EvidenceVerify | null;
  summary: string | null;
}

/** One gate decision; `actor_role` is null on events from before roles. */
export interface GateDecision {
  event_id: number;
  at: string;
  decision: string;
  gate: string;
  by: string | null;
  actor_role: string | null;
  actor_label: string | null;
  reason: string | null;
  override_verify: boolean;
  review_skipped: boolean;
  text: string;
}

export interface StoryDetail extends Story {
  decisions?: GateDecision[];
  events: StoryEvent[];
  notes: StoryNote[];
  code_diff: string | null;
  evidence: StoryEvidence | null;
}

export interface AppSettings {
  default_model: string | null;
  /** max LLM calls generating at once (any number of stories in flight) */
  model_slots: number;
  /** max verify runs at once */
  test_slots: number;
  /** @deprecated alias of model_slots, served for one release */
  max_parallel_stories: number;
  story_poll_interval: number;
  auto_approve_after_ai_review: boolean;
  project_root: string | null;
  spec_tools_enabled: boolean;
  tools_max_calls: number;
  tools_timeout_seconds: number;
  tools_deny_globs: string;
  write_tools_enabled: boolean;
  permission_mode: "ask" | "skip" | "strict";
  allowed_commands: string;
  context_files: string;
  verify_command: string;
  verify_fix_rounds: number;
  verify_timeout: number;
  /** bound on the spec -> ai_review reject loop: after this many consecutive
   * AI-review rejections the story parks at human_review (0 = never park) */
  spec_reject_limit: number;
  /** per-round completion budget for the spec writer; raise when specs fail
   *  with "spec phase produced no spec" (model burned it all thinking);
   *  null = the gateway default (FUBALA_MAX_OUTPUT_TOKENS) */
  spec_max_output_tokens: number | null;
  self_update_enabled: boolean;
  spec_writer_prompt: string | null;
  ai_reviewer_prompt: string | null;
  api_auth_enabled: boolean;
  /** wall-clock bound for ONE headless Claude Code child process (the CODE
   *  stage of a headless story); tools_timeout_seconds is untouched by it */
  headless_timeout_seconds: number;
  /** worker pod resources, Kubernetes quantities; applies to the next run */
  worker_cpu_request: string;
  worker_cpu_limit: string;
  worker_memory_request: string;
  worker_memory_limit: string;
  worker_test_memory_cap: string;
  /** where runs execute; see the settings page text */
  run_executor: "in_process" | "verify" | "pod";
  /** max coder runs on the backend node when the dev node is full; 0 = never */
  worker_fallback_parallel: number;
  /** daily retention sweep of the data volume (kill switch) */
  retention_enabled: boolean;
  retention_worktree_days: number;
  retention_headless_days: number;
  retention_cache_limit_gib: number;
  retention_db_backup_days: number;
  /** last 4 chars of the API token; null when none is configured */
  api_token_hint: string | null;
}

export interface RetentionCandidate {
  area: "worktrees" | "headless" | "db_backups" | "caches";
  path: string;
  story_id: string | null;
  reason: string;
  bytes: number;
}

export interface RetentionPreview {
  candidates: RetentionCandidate[];
  totals: Record<string, number>;
  total_bytes: number;
}

export interface DiskUsage {
  repos: { roots: Record<string, number>; total: number };
  headless: number;
  home_caches: number;
  db: number | null;
  db_location: "file" | "external";
}

export type ProjectForge = "gitea" | "azure_devops" | "github" | "bitbucket";

export interface RegenerateRule {
  glob: string;
  command: string;
}

export interface RegenerateRule {
  glob: string;
  command: string;
}

export interface ProjectLiveRepo {
  repo: string;
  primary: boolean;
  status: string;
  reason: string | null;
  running_image: string | null;
  running_tag: string | null;
  newest_build: { tag: string; commit_sha: string; built_at: string } | null;
}

export interface ProjectLive {
  checked_at: string | null;
  repos: ProjectLiveRepo[];
}

export interface Project {
  id: string;
  live?: ProjectLive;
  name: string;
  root: string;
  extra_paths: string[];
  verify_command: string | null;
  /** False when neither the project nor the app setting has a verify command. */
  verify_command_set?: boolean;
  enabled: boolean;
  /** Actor allowed to triage Intake stories; unset means any actor may. */
  coordinator?: string | null;
  /** Who runs this project's stories by default: the internal runner or an
   *  outside agent. Stories without an explicit override inherit this. */
  executor: StoryExecution;
  /** How approving code lands the work: merge into the root checkout, or
   *  push the story branch to the remote (optional Gitea PR). */
  delivery: ProjectDelivery;
  /** Default gate mode this project's new stories inherit at create. */
  default_gate_spec: StoryGate;
  default_gate_code: StoryGate;
  /** Comma-separated glob lists the CODE auto gate checks the diff against:
   *  a diff touching any of these paths fails no_protected_paths /
   *  no_frozen_paths and parks the story at the human gate. */
  protected_globs: string;
  frozen_globs: string;
  /** Land-conflict files matching a glob are rebuilt by the command. */
  regenerate_on_conflict: RegenerateRule[];
  /** Cap on added+removed diff lines for the CODE auto gate. */
  auto_max_diff_lines: number;
  /** Forge the PR fields talk to; unset reads as gitea. */
  forge?: ProjectForge | null;
  pr_api_base: string | null;
  pr_web_base: string | null;
  pr_repo: string | null;
  pr_base_branch: string | null;
  /** Path to the file holding the Gitea API token — never the token itself. */
  pr_token_file: string | null;
  /** Merge train on: gate-approved stories are batched into one PR per window. */
  merge_train: boolean;
  /** false: the repo has no CI land job; a green, up-to-date PR is merged at once. */
  land_job?: boolean;
  post_merge_command?: string | null;
  post_merge_on_red?: PostMergeOnRed;
  /** Server-side: command non-blank and merge train off. */
  post_merge_active?: boolean;
  post_merge?: PostMergeRun | null;
  landing_paused?: boolean;
  landing_pause_reason?: string | null;
  landing_paused_at?: string | null;
  landing_pause_head?: string | null;
  /** Seconds a forming batch waits before flushing. */
  train_window_s: number;
  /** Members at which a forming batch flushes immediately. */
  train_max: number;
  /** Operator pause: forming batches do not depart (joining/judging go on). */
  train_paused?: boolean;
  train_paused_by?: string | null;
  train_pause_reason?: string | null;
  train_paused_at?: string | null;
  /** Approximate token budget for the project brief (default 8000). */
  brief_token_budget: number;
  /** Send only the brief's Owner rules and Non-goals (plus the story's epic
   *  description) to the spec writer. Off by default. */
  brief_in_spec_prompt: boolean;
  memory_in_prompts: boolean;
  /** code-review-graph: an MCP server for CLI sessions plus an impact report
   *  at every code review. Off by default. */
  code_graph_enabled: boolean;
  /** The human-written scope (version 0 = none saved yet). */
  scope?: ProjectScope;
  story_count: number;
  root_exists: boolean;
  root_is_repo: boolean;
}

/** A project's versioned Markdown brief (version 0 = none saved yet). */
export interface ProjectBrief {
  project_id: string;
  version: number;
  body: string;
  author: string;
  updated_at: string | null;
  tokens: number;
  budget: number;
  over_budget: boolean;
  /** Only present when the body is empty: the suggested skeleton. */
  template?: string;
}

export interface DigestStory {
  id: string;
  title: string;
  status: string;
  tier: number | null;
  tier_reason: string | null;
  creator: string;
  tier_decided_by: string | null;
  /** Scope-growth proposal: what grows, why, and the story ids it unlocks;
   *  null on a story filed without a proposal. */
  proposal_grows: string | null;
  proposal_why: string | null;
  proposal_unlocks: string[] | null;
  created_at: string;
}

export interface DigestTierMove {
  story_id: string;
  title: string;
  from: number | null;
  to: number | null;
  reason: string | null;
  at: string;
}

/** The gate decisions of the last 7 days (independent of `since`). */
export interface DigestGateDecisions {
  since: string;
  roles: Record<"human" | "agent" | "auto" | "legacy" | "not_recorded", number>;
  overrides: number;
  review_skipped: number;
  decisions: (GateDecision & { story_id: string; title: string })[];
}

/** Stories added and tier moves since `since`, plus every proposed story. */
export interface ProjectDigest {
  since: string;
  stories: DigestStory[];
  tier_moves: DigestTierMove[];
  /** Diff scope verdicts stored since `since`, per verdict. */
  scope_verdicts: { in_scope: number; out_of_scope: number; scope_growth: number };
  proposals: DigestStory[];
  gate_decisions?: DigestGateDecisions;
}

/** One review window of a project: from_sha..to_sha, open until done. */
export interface ReviewCycle {
  id: string;
  from_sha: string;
  to_sha: string;
  review_story_id: string | null;
  status: "open" | "done" | "abandoned";
  postponed_at: string | null;
  postponed_by: string | null;
  postpone_reason: string | null;
  opened_at: string;
  completed_at: string | null;
}

/** Review cadence of a project: commits landed since the last review. */
export interface ProjectReviewStatus {
  review_every: number;
  status: "ok" | "unavailable" | "off";
  last_cycle: ReviewCycle | null;
  commits_since: number | null;
  baseline_sha: string | null;
  note: string | null;
  next_trigger_in: number | null;
  open_cycle: ReviewCycle | null;
}

/** A project's versioned, human-written scope (version 0 = none saved yet). */
export interface ProjectScope {
  version: number;
  in_scope: string;
  out_of_scope: string;
  boundaries: string;
  author: string;
  created_at: string | null;
}

/** PUT result: saved, or refused because base_version was stale. */
export type ScopeSaveResult =
  | { ok: true; scope: ProjectScope }
  | { ok: false; current: ProjectScope; message: string };

export interface ProjectBriefVersionInfo {
  version: number;
  author: string;
  created_at: string;
  tokens: number;
}

/** PUT result: saved, or refused because base_version was stale. */
export type BriefSaveResult =
  | { ok: true; brief: ProjectBrief }
  | { ok: false; current: ProjectBrief; message: string };

export interface ConflictRound {
  round: number;
  max_rounds: number;
  files: string[];
  landed_ids: string[];
  /** clean merge | coder | regenerate | regenerate+coder | unknown; null while running */
  mode: string | null;
  /** re-landing | parked | running */
  outcome: string;
  park_reason: string | null;
}

/** One merge-train batch as served by GET /projects/{id}/train. */
export interface TrainBatch {
  id: string;
  /** forming | open | merged | red */
  state: string;
  pr_url: string | null;
  pr_index: number | null;
  head_sha: string | null;
  red_runs: number;
  infra_retries?: number;
  /** Failing pytest test ids from the CI log (red batches). */
  failed_tests?: string[];
  ci_status?: string | null;
  next_attempt_at?: string | null;
  age_s?: number | null;
  /** Latest state per CI context; only with ?contexts=true on open batches. */
  ci_contexts?: Record<string, string> | null;
  parent_batch_id: string | null;
  created_at: string | null;
  members: {
    id: string;
    title: string | null;
    status: string | null;
    conflict_rounds?: ConflictRound[];
  }[];
}

export interface Epic {
  id: string;
  title: string;
  description: string;
  goal: string;
  in_scope: string;
  out_of_scope: string;
  done_criterion: string;
  status: string;
  state: string | null;
  is_maintenance: boolean;
  projects: { project_id: string; rank: number | null }[];
  story_count: number;
  done_count: number;
  waiting_count: number;
  target_branch: string | null;
  verify_command: string | null;
}

/** One cron match of a schedule: a filed story, a recorded skip or a failed firing. */
export interface ScheduleFiring {
  fired_at: string;
  outcome: "filed" | "skipped" | "failed";
  story_id: string | null;
  reason: string | null;
}

/** A cron-driven story template (Settings, Schedules tab). */
export interface Schedule {
  id: string;
  name: string;
  project_id: string;
  cron: string;
  timezone: string;
  title: string;
  description: string;
  acceptance: string;
  kind: StoryKind;
  enabled: boolean;
  /** The open pull requests pasted into each filed story; null for none. */
  input_block: { kind: "open_pull_requests"; head_prefix: string } | null;
  /** Stamped on every story the schedule files. */
  gate_spec: StoryGate;
  gate_code: StoryGate;
  /** UTC; null while the schedule is paused. */
  next_run: string | null;
  /** The newest filed story with its current status; null when none was filed. */
  last_run: { fired_at: string; story_id: string; outcome: string } | null;
  skip_count: number;
  /** Newest first, at most 20. */
  firings: ScheduleFiring[];
}

/** The editable fields of a schedule. */
export type ScheduleInput = Pick<
  Schedule,
  | "name"
  | "project_id"
  | "cron"
  | "timezone"
  | "title"
  | "description"
  | "acceptance"
  | "kind"
  | "enabled"
  | "input_block"
  | "gate_spec"
  | "gate_code"
>;

/** One row of GET /api/v1/my_work. Unused fields are null. `kind` is a
 * string, not a union: new server kinds need no UI change. */
export interface MyWorkItem {
  kind: string;
  story_id: string | null;
  epic_id: string | null;
  target_branch: string | null;
  batch_id: string | null;
  project_id: string | null;
  project: string | null;
  title: string;
  since: string | null;
  age_h: number | null;
  stale: boolean;
  action: string | null;
  link: string | null;
  detail: string | null;
  stage: string | null;
  waiting_on: string | null;
  /** memory items only: at most 20 candidates, or the two contradicting facts. */
  facts?: {
    id: string;
    kind: string;
    text: string;
    story_id: string | null;
    /** proposed lessons only: every story that was rejected for the reason. */
    story_ids?: string[];
    /** contradiction facts only; `quote` for owner rules only. */
    source?: string;
    date?: string | null;
    quote?: string | null;
  }[];
  /** memory_contradiction and memory_question items only. */
  contradiction_id?: string;
}

export interface AskRow {
  kind: "story" | "epic";
  id: string;
  title: string;
  state: "building" | "merged" | "off" | "shadow" | "live" | "dropped";
  state_since: string;
  state_detail: string | null;
  idle_days: number;
}

export interface MyWorkResponse {
  as: string;
  view: string;
  generated_at: string;
  items: MyWorkItem[];
  your_asks?: AskRow[];
  finished_asks?: AskRow[];
}

export interface ProjectEpicCounts {
  total: number;
  done: number;
  in_flight: number;
  backlog: number;
  failed: number;
}

export interface ProjectEpicRow {
  id: string;
  title: string;
  status: string;
  state: string | null;
  rank: number | null;
  is_maintenance: boolean;
  counts: ProjectEpicCounts;
  ready_to_close: boolean;
}

export interface ProjectEpicList {
  active_limit: number;
  active_count: number;
  next_planned: { id: string; title: string } | null;
  epics: ProjectEpicRow[];
}
