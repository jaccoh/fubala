import type {
  AppSettings,
  DiskUsage,
  BriefSaveResult,
  Epic,
  Project,
  ProjectForge,
  RegenerateRule,
  ProjectBrief,
  ProjectDigest,
  ProjectReviewStatus,
  ProjectScope,
  ScopeSaveResult,
  ProjectBriefVersionInfo,
  PostMergeOnRed,
  ProjectDelivery,
  ModelsResponse,
  MyWorkResponse,
  RetentionPreview,
  PresetInfo,
  ProviderInfo,
  ProviderLimit,
  Story,
  StoryDetail,
  StoryExecution,
  StoryGate,
  StoryNote,
  Tier,
  ReviewCycle,
  Schedule,
  ScheduleInput,
  ProjectEpicList,
  TrainBatch,
} from "@/types";

const BASE = "/api/v1";

const LIGHT_NULLS = {
  project_id: null,
  epic_id: null,
  promote_of_epic: null,
  schedule_id: null,
  filed_by: null,
  model: null,
  skill: null,
  claimed_by: null,
  claimed_at: null,
  base_ref: null,
  slot_state: null,
  running_tools: [],
  queue_position: null,
  waiting_behind: null,
  live_state: null,
  merged_state: null,
  merged_sha: null,
  merged_branch: null,
  discard_reason: null,
  no_code_reason: null,
  ai_verdict: null,
  fail_kind: null,
  error: null,
  land_wait: null,
  wait_until: null,
  wait_reason: null,
};

/** /api/v1/health payload. The endpoint answers 200 whenever the process
 * serves; `scheduler_stalled` true means the story scheduler's heartbeat
 * went stale (server-side bound: ~2 min): HTTP answers, but nothing is
 * moving stories. `scheduler_last_tick` is the last COMPLETED tick (ISO
 * UTC), i.e. "stalled since". */
export interface HealthStatus {
  status: string;
  version?: string;
  scheduler_last_tick?: string | null;
  scheduler_stalled: boolean;
}

/** Raw download URL for the uncapped story diff (attachment disposition). */
export const diffDownloadUrl = (id: string) =>
  `${BASE}/stories/${id}/diff?download=1`;


/** The caller is not authenticated (401): no valid session cookie, and the
 * silent loopback mint did not help. The sign-in gate takes over. */
export class UnauthorizedError extends Error {
  constructor(message = "authentication required") {
    super(message);
    this.name = "UnauthorizedError";
  }
}

export interface HumanTokenItem {
  id: number;
  label: string;
  hint: string;
  created_at: string;
  revoked_at: string | null;
}

export interface HumanTokenIssued {
  id: number;
  label: string;
  hint: string;
  created_at: string;
  token: string;
}

/** 401 check that survives a duplicated api module (no `instanceof` alone). */
export function isUnauthorized(e: unknown): boolean {
  return (
    e instanceof UnauthorizedError ||
    (e instanceof Error && e.name === "UnauthorizedError")
  );
}

/** POST the API token once to mint the `fubala_session` cookie.
 * Resolves on 200; throws UnauthorizedError on 401 (wrong/missing token).
 * The token never leaves this call: no web storage, no React state beyond
 * the sign-in form's own uncontrolled value. */
export async function signInWithToken(token: string): Promise<void> {
  const res = await fetch(`${BASE}/auth/session`, {
    method: "POST",
    headers: { Authorization: `Bearer ${token}` },
  });
  if (res.status === 200) return;
  if (res.status === 401) throw new UnauthorizedError();
  throw new Error(`${res.status} ${res.statusText}`);
}

async function json<T>(res: Response): Promise<T> {
  if (!res.ok) {
    const body = await res.json().catch(() => ({}) as { detail?: string });
    if (res.status === 401) throw new UnauthorizedError(body.detail ?? `${res.status} ${res.statusText}`);
    throw new Error(body.detail ?? `${res.status} ${res.statusText}`);
  }
  return res.json() as Promise<T>;
}

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  let res = await fetch(`${BASE}${path}`, init);
  if (res.status === 401) {
    // One silent attempt to mint the session cookie (loopback needs no
    // credential), then one retry. When that still 401s the caller sees an
    // UnauthorizedError so the sign-in gate can take over.
    try {
      await fetch(`${BASE}/auth/session`, { method: "POST" });
    } catch {
      /* offline / network gone: fall through to the error below */
    }
    res = await fetch(`${BASE}${path}`, init);
  }
  return json<T>(res);
}

export const api = {
  /** The serving probe. It answers 200 with the HealthStatus body whenever
   * the process serves (the stall signal is body-only), so a plain fetch is
   * enough — but it bypasses req() all the same: /health is auth-exempt, so
   * the 401 session-mint retry there never applies. */
  health: async (): Promise<HealthStatus> => {
    const res = await fetch(`${BASE}/health`);
    return (await res.json()) as HealthStatus;
  },
  models: () => req<ModelsResponse>("/models"),

  // ---- stories -------------------------------------------------------

  /** The light list: no long texts. The server leaves null fields out; they
   * are filled back in so a row never differs from a full one by `undefined`. */
  listStories: async () => {
    const rows = await req<Story[]>("/stories?view=light");
    return rows.map((row): Story => ({ ...LIGHT_NULLS, ...row }));
  },
  myWork: (name: string) =>
    req<MyWorkResponse>(`/my_work?as=${encodeURIComponent(name)}`),
  createStory: (body: {
    title: string;
    description?: string;
    acceptance?: string;
    model?: string;
    project_id?: string;
    epic_id?: string;
    depends_on?: string[];
    refs?: string[];
    /** Explicit per-story override; omit the key to inherit Project.executor. */
    execution?: "internal" | "headless";
    kind?: string;
    gate_spec?: StoryGate;
    gate_code?: StoryGate;
    priority?: "normal" | "urgent";
  }) =>
    req<Story>("/stories", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  addStoryNote: (id: string, body: string) =>
    req<StoryNote>(`/stories/${id}/notes`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ body, author: "human" }),
    }),
  getStory: (id: string) => req<StoryDetail>(`/stories/${id}`),
  /** Uncapped live worktree diff (plain text). Throws Error with the server's
   * `detail` on 404 (no worktree / no base_ref / not yet executing). */
  getStoryDiff: async (id: string, download = false): Promise<string> => {
    const res = await fetch(
      `${BASE}/stories/${id}/diff${download ? "?download=1" : ""}`,
    );
    if (!res.ok) {
      const body = (await res.json().catch(() => ({}))) as { detail?: string };
      throw new Error(body.detail ?? `${res.status} ${res.statusText}`);
    }
    return res.text();
  },
  /** Raw download URL for the uncapped diff (Content-Disposition: attachment). */
  diffDownloadUrl,
  patchStory: (id: string, body: {
    title?: string;
    description?: string;
    acceptance?: string;
    epic_id?: string | null;
    depends_on?: string[];
    refs?: string[];
    /** Explicit per-story executor; null clears the override (inherit project). */
    execution?: StoryExecution | null;
    kind?: string;
    /** Gate mode switches; only editable while the story is editable. */
    gate_spec?: StoryGate;
    gate_code?: StoryGate;
    priority?: "normal" | "urgent";
  }) =>
    req<Story>(`/stories/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  /** `reason` is required by the server when the story holds unmerged code. */
  deleteStory: async (id: string, reason = "") => {
    const query = new URLSearchParams({ by: "human", reason });
    const res = await fetch(`${BASE}/stories/${id}?${query}`, { method: "DELETE" });
    if (!res.ok) await json(res); // throws with the server's detail
  },
  storyAction: (
    id: string,
    action: "queue" | "unqueue" | "approve" | "reject" | "discard",
    /** JSON body; `max_tool_calls` (number) is accepted on the spec-gate approve. */
    body?: Record<string, string | number>,
  ) =>
    req<Story>(`/stories/${id}/${action}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body ?? {}),
    }),
  /** Close a FAILED or HUMAN_REVIEW story as superseded (work made irrelevant by another).
   * Gate stories get their worktree discarded and an open PR commented + closed, best-effort.
   * Throws Error with the server's `detail` on 409 (still running, done, backlog or queued). */
  supersedeStory: (id: string, by: string, supersededBy: string, reason: string) =>
    req<Story>(`/stories/${id}/supersede`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ by, superseded_by: supersededBy, reason }),
    }),
  /** Intake triage: move an unrefined story to backlog, optionally editing
   * title/description/acceptance. 403 when `by` is not the coordinator, 409 when
   * the story is not unrefined. */
  acceptStory: (
    id: string,
    by: string,
    edits?: { title?: string; description?: string; acceptance?: string },
  ) => {
    const body: Record<string, string> = { by };
    for (const k of ["title", "description", "acceptance"] as const) {
      const v = edits?.[k];
      if (v !== undefined) body[k] = v;
    }
    return req<Story>(`/stories/${id}/accept`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  },
  /** Intake triage: decline an unrefined story. 422 on a blank reason. */
  declineStory: (id: string, by: string, reason: string) =>
    req<Story>(`/stories/${id}/decline`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ by, reason }),
    }),
  /** Intake triage: merge an unrefined story into another story. */
  mergeIntoStory: (id: string, by: string, target: string) =>
    req<Story>(`/stories/${id}/merge_into`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ by, target }),
    }),
  /** Re-arm the landing poller for a failed push+PR story (POST /retry with
   * stage "landing"). 409 when the story has no pull request. */
  retryLanding: (id: string, by: string) =>
    req<Story>(`/stories/${id}/retry`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ stage: "landing", by }),
    }),
  /** Retry at stage "queued" on a fresh branch from the target tip (POST
   * /retry with fresh_branch). 400/409 when the story state forbids it. */
  retryFresh: (id: string, by: string, reason: string) =>
    req<Story>(`/stories/${id}/retry`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ stage: "queued", fresh_branch: true, by, reason }),
    }),

  /** Run an INCOMPLETE code review again (POST /retry with stage "ai_review").
   * 409 when the verdict or the tree forbids it. */
  retryReview: (id: string, by: string, reason: string) =>
    req<Story>(`/stories/${id}/retry`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ stage: "ai_review", by, reason }),
    }),

  // ---- projects -------------------------------------------------------

  browseFolders: (path?: string) =>
    req<{ path: string; parent: string | null; dirs: { name: string; path: string }[]; home: string }>(
      `/projects/fs/browse${path ? `?path=${encodeURIComponent(path)}` : ""}`,
    ),
  listProjects: () => req<Project[]>("/projects"),
  createProject: (body: {
    name: string;
    root: string;
    extra_paths?: string[];
    verify_command?: string;
    executor?: StoryExecution;
    delivery?: ProjectDelivery;
    forge?: ProjectForge;
    default_gate_spec?: StoryGate;
    default_gate_code?: StoryGate;
    protected_globs?: string;
    frozen_globs?: string;
    regenerate_on_conflict?: RegenerateRule[] | null;
    auto_max_diff_lines?: number;
    merge_train?: boolean;
    land_job?: boolean;
    train_window_s?: number;
    train_max?: number;
    pr_api_base?: string;
    pr_web_base?: string;
    pr_repo?: string;
    pr_base_branch?: string;
    pr_token_file?: string;
  }) =>
    req<Project>("/projects", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  patchProject: (
    id: string,
    body: {
      name?: string;
      root?: string;
      extra_paths?: string[];
      verify_command?: string;
      post_merge_command?: string;
      post_merge_on_red?: PostMergeOnRed;
      enabled?: boolean;
      executor?: StoryExecution;
      delivery?: ProjectDelivery;
      forge?: ProjectForge;
      default_gate_spec?: StoryGate;
      default_gate_code?: StoryGate;
      protected_globs?: string;
      frozen_globs?: string;
      regenerate_on_conflict?: RegenerateRule[] | null;
      auto_max_diff_lines?: number;
      merge_train?: boolean;
      land_job?: boolean;
      train_window_s?: number;
      train_max?: number;
      brief_token_budget?: number;
      brief_in_spec_prompt?: boolean;
      memory_in_prompts?: boolean;
      code_graph_enabled?: boolean;
      pr_api_base?: string;
    pr_web_base?: string;
      pr_repo?: string;
      pr_base_branch?: string;
      pr_token_file?: string;
    },
  ) =>
    req<Project>(`/projects/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  resumeLanding: (id: string, body: { by: string; reason: string }) =>
    req<Project>(`/projects/${id}/landing/resume`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  deleteProject: async (id: string) => {
    const res = await fetch(`${BASE}/projects/${id}`, { method: "DELETE" });
    if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  },
  /** The project's brief: current, or an old `version`. */
  getProjectBrief: (id: string, version?: number) =>
    req<ProjectBrief>(
      `/projects/${id}/brief${version === undefined ? "" : `?version=${version}`}`,
    ),
  /** Save a new brief version against `baseVersion`; a 409 (someone saved
   *  in between) comes back as `ok: false` with the server's current brief. */
  putProjectBrief: async (
    id: string,
    body: { body: string; base_version: number; author: string },
  ): Promise<BriefSaveResult> => {
    const init: RequestInit = {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    };
    let res = await fetch(`${BASE}/projects/${id}/brief`, init);
    if (res.status === 401) {
      await fetch(`${BASE}/auth/session`, { method: "POST" }).catch(() => undefined);
      res = await fetch(`${BASE}/projects/${id}/brief`, init);
    }
    if (res.status === 409) {
      const detail = (await res.json()).detail as { message: string; current: ProjectBrief };
      return { ok: false, current: detail.current, message: detail.message };
    }
    return { ok: true, brief: await json<ProjectBrief>(res) };
  },
  listProjectBriefVersions: (id: string) =>
    req<ProjectBriefVersionInfo[]>(`/projects/${id}/brief/versions`),
  getProjectDigest: (id: string, since?: string) =>
    req<ProjectDigest>(
      `/projects/${id}/digest${since ? `?since=${encodeURIComponent(since)}` : ""}`,
    ),
  getProjectReviewStatus: (id: string) =>
    req<ProjectReviewStatus>(`/projects/${id}/review-status`),
  listProjectReviewCycles: (id: string) =>
    req<ReviewCycle[]>(`/projects/${id}/review-cycles`),
  /** Human only: a 403 throws with the server's detail. */
  releaseProposal: (id: string) =>
    req<unknown>(`/stories/${id}/proposal/release`, { method: "POST" }),
  declineProposal: (id: string, reason: string) =>
    req<unknown>(`/stories/${id}/proposal/decline`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reason }),
    }),
  getProjectScope: (id: string) => req<ProjectScope>(`/projects/${id}/scope`),
  /** Save a new scope version (human only); a 409 comes back as `ok: false`,
   *  a 403 throws with the server's detail. */
  putProjectScope: async (
    id: string,
    body: {
      in_scope: string;
      out_of_scope: string;
      boundaries: string;
      base_version: number;
      author: string;
    },
  ): Promise<ScopeSaveResult> => {
    const init: RequestInit = {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    };
    let res = await fetch(`${BASE}/projects/${id}/scope`, init);
    if (res.status === 401) {
      await fetch(`${BASE}/auth/session`, { method: "POST" }).catch(() => undefined);
      res = await fetch(`${BASE}/projects/${id}/scope`, init);
    }
    if (res.status === 409) {
      const detail = (await res.json()).detail as { message: string; current: ProjectScope };
      return { ok: false, current: detail.current, message: detail.message };
    }
    if (res.status === 403) {
      const detail = (await res.json().catch(() => ({}))).detail;
      throw new Error(typeof detail === "string" ? detail : "403 Forbidden");
    }
    return { ok: true, scope: await json<ProjectScope>(res) };
  },
  /** The project's merge-train batches (board train panel). */
  projectTrain: (id: string) => req<TrainBatch[]>(`/projects/${id}/train`),

  // ---- epics -------------------------------------------------------------

  listEpics: () => req<Epic[]>("/epics"),
  listProjectEpics: (projectId: string) =>
    req<ProjectEpicList>(`/projects/${projectId}/epics`),
  rankEpic: (projectId: string, epicId: string, rank: number) =>
    req<ProjectEpicList>(`/projects/${projectId}/epics/${epicId}/rank`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ rank }),
    }),
  activateEpic: (id: string) => req<unknown>(`/epics/${id}/activate`, { method: "POST" }),
  createEpic: (body: {
    title: string;
    description?: string;
    projects?: string[];
    target_branch?: string;
  }) =>
    req<Epic>("/epics", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  patchEpic: (
    id: string,
    body: {
      title?: string;
      description?: string;
      status?: string;
      target_branch?: string;
      verify_command?: string;
    },
  ) =>
    req<Epic>(`/epics/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  syncEpicMain: (id: string, project?: string) =>
    req<unknown>(`/epics/${id}/sync-main`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(project ? { project } : {}),
    }),
  promoteEpic: (id: string, by: string, project?: string) =>
    req<unknown>(`/epics/${id}/promote`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ by, ...(project ? { project } : {}) }),
    }),
  abandonEpic: (id: string) => req<unknown>(`/epics/${id}/abandon`, { method: "POST" }),
  deleteEpic: async (id: string) => {
    const res = await fetch(`${BASE}/epics/${id}`, { method: "DELETE" });
    if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  },

  // ---- schedules ---------------------------------------------------------

  listSchedules: () => req<Schedule[]>("/schedules"),
  createSchedule: (body: ScheduleInput) =>
    req<Schedule>("/schedules", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  patchSchedule: (id: string, body: Partial<ScheduleInput>) =>
    req<Schedule>(`/schedules/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  deleteSchedule: async (id: string) => {
    const res = await fetch(`${BASE}/schedules/${id}`, { method: "DELETE" });
    if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  },

  // ---- providers -------------------------------------------------------

  listProviders: () => req<ProviderInfo[]>("/providers"),
  listPresets: () => req<PresetInfo[]>("/providers/presets"),
  createProvider: (body: {
    preset: string;
    id?: string;
    display_name?: string;
    base_url?: string;
    env_key?: string;
    api_key?: string;
  }) =>
    req<ProviderInfo>("/providers", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  patchProvider: (
    id: string,
    body: {
      display_name?: string;
      base_url?: string;
      env_key?: string;
      litellm_prefix?: string;
      enabled?: boolean;
    },
  ) =>
    req<ProviderInfo>(`/providers/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  deleteProvider: async (id: string) => {
    const res = await fetch(`${BASE}/providers/${id}`, { method: "DELETE" });
    if (!res.ok) {
      const body = await res.json().catch(() => ({}) as { detail?: string });
      throw new Error(body.detail ?? `${res.status} ${res.statusText}`);
    }
  },
  setProviderKey: (id: string, key: string) =>
    req<ProviderInfo>(`/providers/${id}/key`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key }),
    }),
  addProviderModel: (id: string, body: { model_id: string; skill?: Tier; cost?: Tier }) =>
    req<ProviderInfo>(`/providers/${id}/models`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  updateProviderModel: (
    id: string,
    rowId: number,
    body: { skill?: Tier; cost?: Tier; enabled?: boolean },
  ) =>
    req<ProviderInfo>(`/providers/${id}/models/${rowId}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  getSettings: () => req<AppSettings>("/settings"),
  patchSettings: (body: Partial<AppSettings>) =>
    req<AppSettings>("/settings", {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  getRetentionPreview: () => req<RetentionPreview>("/settings/retention/preview"),
  getDiskUsage: () => req<DiskUsage>("/settings/disk-usage"),
  getPromptDefaults: () =>
    req<{ spec_writer_prompt: string; ai_reviewer_prompt: string }>("/settings/prompt_defaults"),

  // ---- auth -------------------------------------------------------------

  /** Mint/rotate the API token. The full token appears exactly once, here. */
  rotateApiToken: () =>
    req<{ token: string; hint: string | null; rotated: boolean }>("/auth/token", {
      method: "POST",
    }),
  deleteApiToken: () =>
    req<{ hint: string | null }>("/auth/token", { method: "DELETE" }),
  whoami: () => req<{ role: string; bootstrap: boolean }>("/auth/whoami"),
  listHumanTokens: () => req<HumanTokenItem[]>("/auth/human-tokens"),
  /** The token value appears exactly once, in this response. */
  issueHumanToken: (label: string) =>
    req<HumanTokenIssued>("/auth/human-tokens", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ label }),
    }),
  revokeHumanToken: (id: number) =>
    req<HumanTokenItem>(`/auth/human-tokens/${id}`, { method: "DELETE" }),
  /** Ask the server to set the HttpOnly session cookie (loopback only). */
  mintSession: () => req<{ ok: boolean; cookie: string }>("/auth/session", { method: "POST" }),
  deleteProviderModel: async (id: string, rowId: number) => {
    const res = await fetch(`${BASE}/providers/${id}/models/${rowId}`, { method: "DELETE" });
    if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  },
  /** Active provider usage-limit holds (headless 429/usage-limit answers). */
  fetchProviderLimits: () => req<ProviderLimit[]>("/providers/limits"),
  /** Forget a provider's usage-limit hold so pickup resumes. 404 when none. */
  clearProviderLimit: async (id: string) => {
    const res = await fetch(`${BASE}/providers/${id}/limits/clear`, { method: "POST" });
    if (!res.ok) {
      const body = await res.json().catch(() => ({}) as { detail?: string });
      throw new Error(body.detail ?? `${res.status} ${res.statusText}`);
    }
  },
};
