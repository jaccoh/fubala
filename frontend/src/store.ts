import { create } from "zustand";

import { api, isUnauthorized } from "@/api";
import { playReviewDing } from "@/utils/softDing";
import { lightStory, parseActivityEvent } from "@/types";
import { parseLocation } from "@/url";
import type {
  AppSettings,
  Epic,
  MergedFilter,
  ModelsResponse,
  Project,
  ProjectForge,
  RegenerateRule,
  PostMergeOnRed,
  ProjectDelivery,
  ProviderInfo,
  ProviderLimit,
  SlotState,
  Story,
  StoryActivityEvent,
  StoryDetail,
  StoryExecution,
  StoryGate,
  RunningTool,
  StoryProgress,
  Tier,
} from "@/types";

let boardEvents: EventSource | null = null;
let healthTimer: ReturnType<typeof setInterval> | null = null;

const MAX_LOG = 16_000;
const MAX_ACTIVITY = 500;

/** How often the board polls /api/v1/health for the scheduler heartbeat.
 * Slow on purpose: this is a liveness signal, not live data — the server
 * flags a stall after ~2 min (3x the poll interval, whichever is longer). */
export const HEALTH_POLL_MS = 15_000;

/** One health poll: stamp or clear `schedulerStalledSince`. Everything is
 * inside the promise chain (a missing `api.health` in tests or a dropped
 * network just rejects into the catch), so a failing poll can never throw
 * into the interval. */
function pollSchedulerHealth(): void {
  Promise.resolve()
    .then(() => api.health())
    .then((h) => {
      useStore.setState({
        schedulerStalledSince: h.scheduler_stalled
          ? h.scheduler_last_tick ?? null
          : null,
      });
    })
    .catch(() => {
      /* unreachable server: keep the last known banner state */
    });
}

/** Debounce window for story-detail refetches triggered by board SSE events. */
export const DETAIL_REFRESH_MS = 300;

/** Single pending detail refresh (one shared board EventSource → one timer). */
let detailRefreshTimer: ReturnType<typeof setTimeout> | null = null;
let detailRefreshId: string | null = null;

/** Cancel any pending detail refresh (used when the panel closes). */
function clearDetailRefresh(): void {
  if (detailRefreshTimer !== null) clearTimeout(detailRefreshTimer);
  detailRefreshTimer = null;
  detailRefreshId = null;
}

/**
 * Debounced refresh of the open story detail.
 *
 * SSE can burst (story + story_note + future run-activity kinds), so every
 * event that can change detail calls this instead of hitting `GET /stories/:id`
 * directly; a burst collapses into a single request. The guard is re-checked at
 * fire time so a stale timer never writes a detail for a closed/other story.
 * Best-effort: errors are swallowed and the panel keeps its previous state.
 */
function scheduleDetailRefresh(id: string): void {
  if (useStore.getState().openStoryId !== id) return;
  if (detailRefreshTimer !== null) clearTimeout(detailRefreshTimer);
  detailRefreshId = id;
  detailRefreshTimer = setTimeout(() => {
    detailRefreshTimer = null;
    const target = detailRefreshId;
    detailRefreshId = null;
    if (target === null || useStore.getState().openStoryId !== target) return;
    api
      .getStory(target)
      .then((detail) => {
        if (useStore.getState().openStoryId !== target) return;
        useStore.setState((st) => ({
          storyDetail: detail,
          storyDetailError: null,
          // replay the run from persisted events (dedupes live SSE additions)
          storyActivity: {
            ...st.storyActivity,
            [target]: activityFromEvents(detail.events),
          },
          stories: st.stories.some((s) => s.id === detail.id)
            ? st.stories.map((s) => (s.id === detail.id ? { ...s, ...lightStory(detail) } : s))
            : st.stories,
        }));
      })
      .catch(() => {
        /* detail refresh is best-effort */
      });
  }, DETAIL_REFRESH_MS);
}

interface FubalaState {
  view: "board" | "settings" | "projects";
  /**
   * True when init's first API call came back 401: no session cookie and not
   * loopback. App.tsx renders the sign-in gate instead of the shell (which
   * also keeps its SSE streams unmounted while signed out).
   */
  authRequired: boolean;
  /**
   * True once the URL has been read into state (init → applyLocation).
   * Guards the history writer in App.tsx so init defaults never clobber
   * deep-link params before the restore has happened.
   */
  urlRestored: boolean;
  /** Init loads that failed (non-401), shown by the init error banner. */
  initErrors: { part: string; message: string }[];
  models: ModelsResponse | null;
  stories: Story[];
  openStoryId: string | null;
  storyDetail: StoryDetail | null;
  /** why the open story's detail could not be loaded */
  storyDetailError: string | null;
  /** live runner output per story id */
  storyLogs: Record<string, string>;
  /** latest budget snapshot per story id (from story_progress round events) */
  storyProgress: Record<string, StoryProgress>;
  /** open coder tool calls per story id, oldest first */
  storyRunningTools: Record<string, RunningTool[]>;
  /** live activity events per story id, appended from story_progress SSE */
  storyActivity: Record<string, StoryActivityEvent[]>;

  providers: ProviderInfo[];
  /** active provider usage-limit holds (headless 429s); refreshed on init,
   * on every board story event and by the board's badge poll */
  providerLimits: ProviderLimit[];
  appSettings: AppSettings | null;
  projects: Project[];
  epics: Epic[];
  epicFilter: string | null;
  projectFilter: string | null;
  setProjectFilter: (id: string | null) => void;
  mergedFilter: MergedFilter | null;
  setMergedFilter: (value: MergedFilter | null) => void;

  /** ID of the story whose toast is currently showing (null = no toast) */
  pendingToastId: string | null;

  /** When the scheduler heartbeat last went stale (ISO UTC from
   * /api/v1/health), or null while it is healthy. The board renders a stall
   * banner from this; polled every HEALTH_POLL_MS. */
  schedulerStalledSince: string | null;

  init: () => Promise<void>;
  /**
   * Read a location into state: sets `view` and filters, and opens the story
   * named by `?story=` — but only if it exists in the already-loaded `stories`
   * list (stale/unknown ids are ignored so the panel never opens empty).
   * A location without a resolvable `?story=` closes any open panel, so state
   * always converges to what the URL describes. Injectable loc = testable
   * without jsdom.
   */
  applyLocation: (loc: { pathname: string; search: string }) => Promise<void>;
  setView: (view: "board" | "settings" | "projects") => void;
  refreshStories: () => Promise<void>;
  openStory: (id: string) => Promise<void>;
  closeStory: () => void;
  createStory: (form: {
    title: string;
    description?: string;
    acceptance?: string;
    model?: string;
    project_id?: string;
    refs?: string[];
    execution?: "internal" | "headless";
    gate_spec?: StoryGate;
    gate_code?: StoryGate;
    priority?: "normal" | "urgent";
  }) => Promise<void>;
  deleteStory: (id: string, reason?: string) => Promise<void>;
  storyAction: (
    id: string,
    action: "queue" | "unqueue" | "approve" | "reject" | "discard",
    /** JSON body; `max_tool_calls` (number) is accepted on the spec-gate approve. */
    body?: Record<string, string | number>,
  ) => Promise<void>;
  /** Close a FAILED or HUMAN_REVIEW story as superseded (dedicated endpoint, 409 otherwise). */
  supersedeStory: (id: string, by: string, supersededBy: string, reason: string) => Promise<void>;
  /** Intake triage actions; errors (403/409/422/404) propagate to the caller. */
  acceptStory: (
    id: string,
    by: string,
    edits?: { title?: string; description?: string; acceptance?: string },
  ) => Promise<void>;
  declineStory: (id: string, by: string, reason: string) => Promise<void>;
  mergeIntoStory: (id: string, by: string, target: string) => Promise<void>;
  /** Re-arm the landing poller for a failed push+PR story (retry to `landing`). */
  retryLanding: (id: string, by: string) => Promise<void>;
  /** Retry a failed story from the current target tip (fresh branch, PR closed). */
  retryFresh: (id: string, by: string, reason: string) => Promise<void>;
  /** Run an INCOMPLETE code review again (retry to `ai_review`). */
  retryReview: (id: string, by: string, reason: string) => Promise<void>;
  connectBoard: () => void;
  /** Dismiss the current toast (if any) */
  dismissToast: () => void;

  refreshProviders: () => Promise<void>;
  refreshProviderLimits: () => Promise<void>;
  clearProviderLimit: (id: string) => Promise<void>;
  createProvider: (form: {
    preset: string;
    id?: string;
    display_name?: string;
    base_url?: string;
    env_key?: string;
    api_key?: string;
  }) => Promise<void>;
  patchProvider: (
    id: string,
    body: {
      display_name?: string;
      base_url?: string;
      env_key?: string;
      enabled?: boolean;
    },
  ) => Promise<void>;
  deleteProvider: (id: string) => Promise<void>;
  setProviderKey: (id: string, key: string) => Promise<void>;
  addProviderModel: (id: string, model_id: string, skill: Tier, cost: Tier) => Promise<void>;
  updateProviderModel: (
    id: string,
    rowId: number,
    body: { skill?: Tier; cost?: Tier; enabled?: boolean },
  ) => Promise<void>;
  deleteProviderModel: (id: string, rowId: number) => Promise<void>;
  patchAppSettings: (body: Partial<AppSettings>) => Promise<void>;
  refreshSettings: () => Promise<void>;

  refreshProjects: () => Promise<void>;
  refreshEpics: () => Promise<void>;
  setEpicFilter: (epicId: string | null) => void;
  createEpic: (title: string, projectId?: string, targetBranch?: string) => Promise<Epic | null>;
  /** "locked" when the server refused with 409 (a story has started). */
  patchEpicTargetBranch: (id: string, targetBranch: string) => Promise<"ok" | "locked" | "error">;
  patchEpicVerifyCommand: (id: string, command: string) => Promise<boolean>;
  syncEpicMain: (id: string, project?: string) => Promise<void>;
  promoteEpic: (id: string, by: string, project?: string) => Promise<void>;
  abandonEpic: (id: string) => Promise<void>;
  createProject: (body: {
    name: string;
    root: string;
    extra_paths?: string[];
    verify_command?: string;
    executor?: StoryExecution;
    delivery?: ProjectDelivery;
    forge?: ProjectForge;
    merge_train?: boolean;
    land_job?: boolean;
    train_window_s?: number;
    train_max?: number;
    pr_api_base?: string;
    pr_web_base?: string;
    pr_repo?: string;
    pr_base_branch?: string;
    pr_token_file?: string;
  }) => Promise<void>;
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
  ) => Promise<void>;
  deleteProject: (id: string) => Promise<void>;
  patchStoryAction: (
    id: string,
    body: {
      title?: string;
      description?: string;
      acceptance?: string;
      epic_id?: string | null;
      depends_on?: string[];
      refs?: string[];
      execution?: StoryExecution | null;
      kind?: string;
    },
  ) => Promise<void>;
}

function runningToolsOf(stories: Story[]): Record<string, RunningTool[]> {
  const out: Record<string, RunningTool[]> = {};
  for (const s of Array.isArray(stories) ? stories : []) {
    if (s.running_tools && s.running_tools.length > 0) out[s.id] = s.running_tools;
  }
  return out;
}

function upsertStory(stories: Story[], incoming: Story): Story[] {
  const story = lightStory(incoming);
  const idx = stories.findIndex((s) => s.id === story.id);
  if (idx === -1) return [story, ...stories];
  const existing = stories[idx];
  // Stale-event guard: the SSE bus can deliver out of order (or replay after
  // a reconnect). An older snapshot must never overwrite a newer one — the
  // card would jump back to a previous column. Strict `<` so an equal
  // `updated_at` (same-second double publish) still replaces, matching the
  // pre-guard behavior.
  if (story.updated_at < existing.updated_at) return stories;
  const next = stories.slice();
  next[idx] = story;
  return next;
}

/** Activity events (round / tool_call / tool_result) seeded from a story
 * detail's persisted events — the base the live SSE feed appends to. */
function activityFromEvents(
  events: { kind: string; data: string; created_at?: string }[],
): StoryActivityEvent[] {
  const out: StoryActivityEvent[] = [];
  for (const ev of events) {
    const parsed = parseActivityEvent(ev.kind, ev.data);
    if (parsed) out.push(parsed);
  }
  return out.slice(-MAX_ACTIVITY);
}

export const useStore = create<FubalaState>()((set, get) => ({
  view: "board",
  urlRestored: false,
  initErrors: [],
  models: null,
  stories: [],
  openStoryId: null,
  storyDetail: null,
  storyLogs: {},
  storyDetailError: null,
  storyProgress: {},
  storyRunningTools: {},
  storyActivity: {},
  providers: [],
  providerLimits: [],
  appSettings: null,
  projects: [],
  epics: [],
  epicFilter: null,
  projectFilter: null,
  mergedFilter: null,
  pendingToastId: null,
  schedulerStalledSince: null,
  authRequired: false,

  init: async () => {
    const calls: [string, () => Promise<unknown>][] = [
      ["models", () => api.models()],
      ["stories", () => api.listStories()],
      ["providers", () => api.listProviders()],
      ["providers/limits", () => api.fetchProviderLimits()],
      ["settings", () => api.getSettings()],
      ["projects", () => api.listProjects()],
      ["epics", () => api.listEpics()],
    ];
    const results = await Promise.allSettled(calls.map(([, fn]) => fn()));
    // A 401 on any load means the silent loopback mint failed too: the
    // browser is remote and has no session cookie. Show the sign-in gate and
    // reject so App.tsx skips its normal error log for this expected case.
    const unauthorized = results.find(
      (r): r is PromiseRejectedResult => r.status === "rejected" && isUnauthorized(r.reason),
    );
    if (unauthorized) {
      set({ authRequired: true });
      throw unauthorized.reason;
    }
    const [models, stories, providers, providerLimits, appSettings, projects, epics] = results;
    const patch: Partial<FubalaState> = {};
    if (models.status === "fulfilled") patch.models = models.value as ModelsResponse;
    if (stories.status === "fulfilled") {
      const list = stories.value as Story[];
      patch.stories = list.map(lightStory);
      patch.storyRunningTools = runningToolsOf(list);
    }
    if (providers.status === "fulfilled") patch.providers = providers.value as ProviderInfo[];
    if (providerLimits.status === "fulfilled") {
      patch.providerLimits = providerLimits.value as ProviderLimit[];
    }
    if (appSettings.status === "fulfilled") patch.appSettings = appSettings.value as AppSettings;
    if (projects.status === "fulfilled") patch.projects = projects.value as Project[];
    if (epics.status === "fulfilled") patch.epics = epics.value as Epic[];
    const initErrors: { part: string; message: string }[] = [];
    results.forEach((r, i) => {
      if (r.status === "rejected") {
        const e = r.reason;
        initErrors.push({
          part: calls[i][0],
          message: e instanceof Error ? e.message : String(e),
        });
      }
    });
    set({ ...patch, initErrors });
    get().connectBoard();
    await get().applyLocation(document.location);
  },

  applyLocation: async (loc) => {
    const { view, story, project, epic, merged } = parseLocation(loc.pathname, loc.search);
    set({
      view,
      projectFilter: project ?? null,
      epicFilter: epic ?? null,
      mergedFilter: merged ?? null,
    });
    // Only restore a story we actually know about — a stale `?story=` (deleted
    // elsewhere, wrong board) is ignored rather than opening an empty panel.
    const target = story && get().stories.some((s) => s.id === story) ? story : null;
    if (target !== null) {
      if (get().openStoryId !== target) await get().openStory(target);
    } else if (get().openStoryId !== null) {
      get().closeStory();
    }
    set({ urlRestored: true });
  },

  setView: (view) => set({ view }),

  refreshStories: async () => {
    const stories = await api.listStories();
    set({ stories: stories.map(lightStory), storyRunningTools: runningToolsOf(stories) });
    // the list holds no long texts: the open panel reads them from the detail
    const open = get().openStoryId;
    if (open) scheduleDetailRefresh(open);
  },

  openStory: async (id) => {
    clearDetailRefresh(); // drop any pending refresh for the previously open story
    set({ openStoryId: id, storyDetailError: null });
    try {
      const detail = await api.getStory(id);
      if (get().openStoryId !== id) return; // another story was opened meanwhile
      set({
        storyDetail: detail,
        // replay the run from persisted events (refresh mid-run)
        storyActivity: { ...get().storyActivity, [id]: activityFromEvents(detail.events) },
      });
    } catch (e) {
      if (get().openStoryId !== id) return;
      set({ storyDetail: null, storyDetailError: (e as Error).message });
    }
  },

  closeStory: () => {
    clearDetailRefresh();
    set({ openStoryId: null, storyDetail: null });
  },

  createStory: async (form) => {
    const story = await api.createStory(form);
    set({ stories: upsertStory(get().stories, story), view: "board" });
  },

  deleteStory: async (id, reason) => {
    await api.deleteStory(id, reason);
    set({
      stories: get().stories.filter((s) => s.id !== id),
      ...(get().openStoryId === id ? { openStoryId: null, storyDetail: null } : {}),
    });
  },

  storyAction: async (id, action, body) => {
    const story = await api.storyAction(id, action, body);
    set({ stories: upsertStory(get().stories, story) });
    if (get().openStoryId === id) {
      try {
        set({ storyDetail: await api.getStory(id) });
      } catch {
        /* detail refresh is best-effort */
      }
    }
  },

  // Supersede is a dedicated endpoint (only failed or human-review stories
  // may be closed this way), but board handling is identical to any other
  // status change.
  supersedeStory: async (id, by, supersededBy, reason) => {
    const story = await api.supersedeStory(id, by, supersededBy, reason);
    set({ stories: upsertStory(get().stories, story) });
    if (get().openStoryId === id) {
      try {
        set({ storyDetail: await api.getStory(id) });
      } catch {
        /* detail refresh is best-effort */
      }
    }
  },

  // Intake triage: same upsert + best-effort detail refresh as supersede.
  acceptStory: async (id, by, edits) => {
    const story = await api.acceptStory(id, by, edits);
    set({ stories: upsertStory(get().stories, story) });
    if (get().openStoryId === id) {
      try {
        set({ storyDetail: await api.getStory(id) });
      } catch {
        /* detail refresh is best-effort */
      }
    }
  },

  declineStory: async (id, by, reason) => {
    const story = await api.declineStory(id, by, reason);
    set({ stories: upsertStory(get().stories, story) });
    if (get().openStoryId === id) {
      try {
        set({ storyDetail: await api.getStory(id) });
      } catch {
        /* detail refresh is best-effort */
      }
    }
  },

  mergeIntoStory: async (id, by, target) => {
    const story = await api.mergeIntoStory(id, by, target);
    set({ stories: upsertStory(get().stories, story) });
    if (get().openStoryId === id) {
      try {
        set({ storyDetail: await api.getStory(id) });
      } catch {
        /* detail refresh is best-effort */
      }
    }
  },

  // Re-arm the landing poller: failed push+PR stories re-enter `landing`
  // from the failed lane (retry stage "landing"); board handling is the
  // same upsert + best-effort detail refresh as every other action.
  retryLanding: async (id, by) => {
    const story = await api.retryLanding(id, by);
    set({ stories: upsertStory(get().stories, story) });
    if (get().openStoryId === id) {
      try {
        set({ storyDetail: await api.getStory(id) });
      } catch {
        /* detail refresh is best-effort */
      }
    }
  },

  retryFresh: async (id, by, reason) => {
    const story = await api.retryFresh(id, by, reason);
    set({ stories: upsertStory(get().stories, story) });
    if (get().openStoryId === id) {
      try {
        set({ storyDetail: await api.getStory(id) });
      } catch {
        /* detail refresh is best-effort */
      }
    }
  },

  retryReview: async (id, by, reason) => {
    const story = await api.retryReview(id, by, reason);
    set({ stories: upsertStory(get().stories, story) });
    if (get().openStoryId === id) {
      try {
        set({ storyDetail: await api.getStory(id) });
      } catch {
        /* detail refresh is best-effort */
      }
    }
  },

  dismissToast: () => set({ pendingToastId: null }),

  connectBoard: () => {
    if (boardEvents) return;
    boardEvents = new EventSource("/api/v1/stories/events");
    // the scheduler heartbeat rides along with the board's live connection:
    // one immediate check (a stall already in progress shows at load) and
    // then the slow HEALTH_POLL_MS interval
    if (healthTimer === null) {
      pollSchedulerHealth();
      healthTimer = setInterval(pollSchedulerHealth, HEALTH_POLL_MS);
    }
    // EventSource auto-reconnects (server restart / self-update SIGTERM /
    // dropped connection). The bus replays nothing on subscribe, so without
    // a resync the board would silently freeze on pre-restart state until a
    // manual reload. Pull authoritative state on every (re)open.
    boardEvents.onopen = () => {
      get()
        .refreshStories()
        .catch(() => {
          /* resync is best-effort: the next event or open retries it */
        });
    };
    boardEvents.addEventListener("story", (e) => {
      const { story } = JSON.parse((e as MessageEvent).data) as { story: Story };
      const currentPendingId = get().pendingToastId;
      const previous = get().stories.find((s) => s.id === story.id);

      // Check if story just transitioned to human_review
      if (story.status === "human_review" && story.id !== currentPendingId) {
        // Play ding and set toast
        playReviewDing();
        set({ pendingToastId: story.id });
      }
      // a proposal was filed (new story, or one that just moved to proposed):
      // notify the owner once; a repeat event for the same story stays silent
      if (story.status === "proposed" && previous?.status !== "proposed") {
        playReviewDing();
        set({ pendingToastId: story.id });
      }

      set((st) => ({ stories: upsertStory(st.stories, story) }));
      api.listEpics().then((epics) => set({ epics })).catch(() => {});
      // a requeued story is how a hold STARTS; the board's badge poll is how
      // it clears (holds expire server-side without any story event)
      api.fetchProviderLimits().then((providerLimits) => set({ providerLimits })).catch(
        () => {},
      );
      if (get().openStoryId === story.id) {
        scheduleDetailRefresh(story.id); // re-seeds activity from persisted events
        if (story.status !== "in_progress") {
          set((st) => ({ storyLogs: { ...st.storyLogs, [story.id]: "" } }));
        }
      } else if (
        story.status === "human_review" ||
        story.status === "landing" ||
        story.status === "done" ||
        story.status === "failed"
      ) {
        // Omit the finished story's entry; `_drop` only destructures it away.
        const { [story.id]: _drop, ...rest } = get().storyProgress;
        const { [story.id]: _dropTools, ...restTools } = get().storyRunningTools;
        set({ storyProgress: rest, storyRunningTools: restTools });
      }
    });
    boardEvents.addEventListener("story_slot", (e) => {
      // slot_state is in memory on the server and changes without a story
      // write: patch it onto the card, never through upsertStory's
      // updated_at guard
      const { story_id, slot_state } = JSON.parse((e as MessageEvent).data) as {
        story_id: string;
        slot_state: SlotState | null;
      };
      set((st) => ({
        stories: st.stories.map((s) => (s.id === story_id ? { ...s, slot_state } : s)),
      }));
    });
    boardEvents.addEventListener("story_progress", (e) => {
      const { story_id, kind, data } = JSON.parse((e as MessageEvent).data) as {
        story_id: string;
        kind: string;
        data: unknown;
      };
      if (kind === "round") {
        set((st) => ({
          storyProgress: { ...st.storyProgress, [story_id]: data as StoryProgress },
        }));
      }
      if (kind === "tool_started") {
        const tool = data as RunningTool;
        set((st) => ({
          storyRunningTools: {
            ...st.storyRunningTools,
            [story_id]: [
              ...(st.storyRunningTools[story_id] ?? []).filter((t) => t.call_id !== tool.call_id),
              tool,
            ],
          },
        }));
      } else if (kind === "tool_finished") {
        const { call_id } = data as { call_id: string };
        set((st) => ({
          storyRunningTools: {
            ...st.storyRunningTools,
            [story_id]: (st.storyRunningTools[story_id] ?? []).filter((t) => t.call_id !== call_id),
          },
        }));
      }
      if (kind === "round" || kind === "tool_call" || kind === "tool_result" || kind === "headless_stream") {
        set((st) => {
          const current = st.storyActivity[story_id] ?? [];
          const next = [...current, { kind, data } as StoryActivityEvent].slice(-MAX_ACTIVITY);
          return { storyActivity: { ...st.storyActivity, [story_id]: next } };
        });
      }
    });
    boardEvents.addEventListener("story_log", (e) => {
      const { story_id, text } = JSON.parse((e as MessageEvent).data) as {
        story_id: string;
        text: string;
      };
      set((st) => {
        const current = st.storyLogs[story_id] ?? "";
        const next = (current + text).slice(-MAX_LOG);
        return { storyLogs: { ...st.storyLogs, [story_id]: next } };
      });
    });
    boardEvents.addEventListener("story_note", (e) => {
      const { story_id } = JSON.parse((e as MessageEvent).data) as {
        story_id: string;
      };
      if (get().openStoryId === story_id) {
        scheduleDetailRefresh(story_id);
      }
    });
  },

  // ---- providers ---------------------------------------------------------

  refreshProviders: async () => {
    const [providers, models] = await Promise.all([api.listProviders(), api.models()]);
    set({ providers, models });
  },

  refreshProviderLimits: async () => {
    set({ providerLimits: await api.fetchProviderLimits() });
  },

  clearProviderLimit: async (id) => {
    await api.clearProviderLimit(id);
    await get().refreshProviderLimits();
  },

  createProvider: async (form) => {
    await api.createProvider(form);
    await get().refreshProviders();
  },

  patchProvider: async (id, body) => {
    await api.patchProvider(id, body);
    await get().refreshProviders();
  },

  deleteProvider: async (id) => {
    await api.deleteProvider(id);
    await get().refreshProviders();
  },

  setProviderKey: async (id, key) => {
    await api.setProviderKey(id, key);
    await get().refreshProviders();
  },

  addProviderModel: async (id, model_id, skill, cost) => {
    await api.addProviderModel(id, { model_id, skill, cost });
    await get().refreshProviders();
  },

  updateProviderModel: async (id, rowId, body) => {
    await api.updateProviderModel(id, rowId, body);
    await get().refreshProviders();
  },

  deleteProviderModel: async (id, rowId) => {
    await api.deleteProviderModel(id, rowId);
    await get().refreshProviders();
  },

  patchAppSettings: async (body) => {
    set({ appSettings: await api.patchSettings(body) });
  },
  refreshSettings: async () => {
    set({ appSettings: await api.getSettings() });
  },

  refreshProjects: async () => {
    set({ projects: await api.listProjects() });
  },

  refreshEpics: async () => {
    set({ epics: await api.listEpics() });
  },

  setEpicFilter: (epicId) => set({ epicFilter: epicId }),
  setProjectFilter: (id) => set({ projectFilter: id }),
  setMergedFilter: (value) => set({ mergedFilter: value }),

  createEpic: async (title, projectId, targetBranch) => {
    try {
      const branch = targetBranch?.trim();
      const epic = await api.createEpic({
        title,
        ...(projectId ? { projects: [projectId] } : {}),
        ...(branch ? { target_branch: branch } : {}),
      });
      await get().refreshEpics();
      return epic;
    } catch (e) {
      if (targetBranch?.trim()) alert((e as Error).message);
      return null;
    }
  },

  patchEpicTargetBranch: async (id, targetBranch) => {
    try {
      await api.patchEpic(id, { target_branch: targetBranch.trim() });
      await get().refreshEpics();
      return "ok";
    } catch (e) {
      const msg = (e as Error).message;
      alert(msg);
      return /locked/i.test(msg) ? "locked" : "error";
    }
  },

  patchEpicVerifyCommand: async (id, command) => {
    try {
      await api.patchEpic(id, { verify_command: command.trim() });
      await get().refreshEpics();
      return true;
    } catch (e) {
      alert((e as Error).message);
      return false;
    }
  },

  syncEpicMain: async (id, project) => {
    try {
      await api.syncEpicMain(id, project);
      await get().refreshEpics();
    } catch (e) {
      alert((e as Error).message);
    }
  },

  promoteEpic: async (id, by, project) => {
    try {
      await api.promoteEpic(id, by, project);
      await Promise.all([get().refreshEpics(), get().refreshStories()]);
    } catch (e) {
      alert((e as Error).message);
    }
  },

  abandonEpic: async (id) => {
    try {
      await api.abandonEpic(id);
      await Promise.all([get().refreshEpics(), get().refreshStories()]);
    } catch (e) {
      alert((e as Error).message);
    }
  },

  createProject: async (body) => {
    await api.createProject(body);
    await get().refreshProjects();
  },

  patchProject: async (id, body) => {
    await api.patchProject(id, body);
    await get().refreshProjects();
  },

  deleteProject: async (id) => {
    await api.deleteProject(id);
    await Promise.all([get().refreshProjects(), get().refreshStories()]);
  },

  patchStoryAction: async (id, body) => {
    try {
      await api.patchStory(id, body);
      const detail = await api.getStory(id);
      set({
        stories: upsertStory(get().stories, detail),
        storyDetail: get().openStoryId === id ? detail : get().storyDetail,
      });
      api.listEpics().then((epics) => set({ epics })).catch(() => {});
    } catch (e) {
      alert((e as Error).message);
    }
  },
}));
