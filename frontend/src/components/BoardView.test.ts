/**
 * Provider usage-limit badge tests (node env, same pattern as
 * TrainPanel.test.ts: no jsdom, no rendering — only the pure label the
 * board header and the settings ProviderCard share).
 *
 * What is pinned here is the operator-facing contract of a headless 429
 * hold: the badge names the provider, states the local time the hold ends,
 * and adds the date once the reset is no longer today.
 */
import { renderToStaticMarkup } from "react-dom/server";
import { createElement } from "react";
import { describe, expect, it, vi } from "vitest";

import {
  EpicScopePanel,
  abandonAfterConfirm,
  IntakeCardMeta,
  StoryCard,
  NO_EPIC,
  NoScopeHint,
  TaskBadge,
  hasScope,
  matchesEpicFilter,
  providerLimitLabel,
} from "@/components/BoardView";
import { cardVerdictChip, verdictBadge } from "@/components/boardColumns";
import { useStore } from "@/store";
import type { Epic, Project, ProviderLimit, Story } from "@/types";
import { timeAgo } from "@/utils/timeAgo";

const limit = (over: Partial<ProviderLimit> = {}): ProviderLimit =>
  ({
    provider_id: "zai",
    until: "2026-10-26T11:29:59Z",
    reason: "rate limit (headless): Usage limit reached for 5 hour",
    ...over,
  }) as ProviderLimit;

/** local HH:MM of an instant, zero-padded — the same formatting the label
 * uses, derived from the Date so the assertion holds in any test TZ. */
const localHm = (d: Date): string =>
  `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;

describe("providerLimitLabel", () => {
  it("names the provider and the local end time while the hold is today", () => {
    const until = new Date("2026-10-26T11:29:59Z");
    const now = new Date(until.getTime() - 60_000); // one minute earlier:
    // the same local day in every timezone
    expect(providerLimitLabel(limit(), now)).toBe(
      `zai limited until ${localHm(until)}`,
    );
  });

  it("pads the minutes and keeps the provider id", () => {
    const until = new Date("2026-10-26T11:05:09Z");
    const now = until; // same instant: always the same local day
    expect(providerLimitLabel(limit({ until: "2026-10-26T11:05:09Z" }), now)).toBe(
      `zai limited until ${localHm(until)}`,
    );
  });

  it("adds the date once the reset is not today", () => {
    const until = new Date("2026-10-26T11:29:59Z");
    const now = new Date("2026-10-24T09:00:00Z"); // two local days earlier
    // (any TZ offset keeps 26 Oct after 24 Oct)
    expect(providerLimitLabel(limit(), now)).toBe(
      `zai limited until ${until.getDate()} Oct ${localHm(until)}`,
    );
  });
});

describe("AI verdict badges", () => {
  it("shows an amber badge for an incomplete code review", () => {
    expect(verdictBadge("incomplete")).toEqual({
      label: "⚠ incomplete",
      tone: "bg-amber-950/80 text-amber-300",
    });
    expect(cardVerdictChip("incomplete")).toEqual({
      label: "AI incomplete",
      tone: "bg-amber-950/80 text-amber-300",
    });
  });

  it("keeps approved and rejected as they were", () => {
    expect(verdictBadge("approved")?.label).toBe("✓ approved");
    expect(verdictBadge("rejected")?.label).toBe("✗ rejected");
    expect(cardVerdictChip("rejected")?.label).toBe("AI rejected");
    expect(cardVerdictChip("approved")).toBeNull();
    expect(verdictBadge(null)).toBeNull();
  });
});

describe("IntakeCardMeta", () => {
  const created = new Date(Date.now() - 3 * 3600_000).toISOString();
  const story = {
    status: "unrefined",
    created_by: "creator",
    filed_by: "alice-agent",
    created_at: created,
  } as Story;
  const project = { name: "ems-proj", root: "/x" } as Project;
  const render = (s: Story, showProject: boolean) =>
    renderToStaticMarkup(createElement(IntakeCardMeta, { story: s, project, showProject }));

  it("shows filed_by and the age of the filing", () => {
    const html = render(story, false);
    expect(html).toContain("alice-agent");
    expect(html).toContain(timeAgo(created));
  });

  it("shows the project badge only when showProject is true", () => {
    expect(render(story, true)).toContain("ems-proj");
    expect(render(story, false)).not.toContain("ems-proj");
  });

  it("falls back to created_by without filed_by", () => {
    const html = render({ ...story, filed_by: undefined }, false);
    expect(html).toContain("creator");
    expect(html).not.toContain("undefined");
  });
});

describe("hasScope / NoScopeHint", () => {
  const withScope = (scope?: Partial<NonNullable<Project["scope"]>>): Project =>
    ({ id: "p", name: "p", scope }) as unknown as Project;

  it("is false for undefined, version 0 and all-blank scopes", () => {
    expect(hasScope(undefined)).toBe(false);
    expect(hasScope(withScope(undefined))).toBe(false);
    expect(
      hasScope(withScope({ version: 0, in_scope: "", out_of_scope: "", boundaries: "" })),
    ).toBe(false);
    expect(
      hasScope(withScope({ version: 2, in_scope: " ", out_of_scope: "\n", boundaries: "" })),
    ).toBe(false);
  });

  it("is true when any field has text", () => {
    expect(hasScope(withScope({ version: 1, in_scope: "the api" }))).toBe(true);
    expect(hasScope(withScope({ version: 1, boundaries: "no db changes" }))).toBe(true);
  });

  it("renders the amber no-scope badge", () => {
    const html = renderToStaticMarkup(createElement(NoScopeHint));
    expect(html).toContain("no scope set");
    expect(html).toContain("title=");
    expect(html).toContain("amber");
  });
});

describe("matchesEpicFilter", () => {
  const inEpic = { epic_id: "a1b2c3" };
  const noEpic = { epic_id: null };
  const emptyEpic = { epic_id: "" };

  it("matches every story when the filter is null", () => {
    expect(matchesEpicFilter(inEpic, null)).toBe(true);
    expect(matchesEpicFilter(noEpic, null)).toBe(true);
  });

  it("matches only stories without an epic for NO_EPIC", () => {
    expect(NO_EPIC).toBe("none");
    expect(matchesEpicFilter(noEpic, NO_EPIC)).toBe(true);
    expect(matchesEpicFilter(emptyEpic, NO_EPIC)).toBe(true);
    expect(matchesEpicFilter(inEpic, NO_EPIC)).toBe(false);
  });

  it("matches only stories of the given epic for an id", () => {
    expect(matchesEpicFilter(inEpic, "a1b2c3")).toBe(true);
    expect(matchesEpicFilter(inEpic, "ffff")).toBe(false);
    expect(matchesEpicFilter(noEpic, "a1b2c3")).toBe(false);
  });
});

describe("TaskBadge", () => {
  it("renders a task badge only for kind task", () => {
    expect(renderToStaticMarkup(createElement(TaskBadge, { story: { kind: "task" } }))).toContain(
      ">task<",
    );
    expect(renderToStaticMarkup(createElement(TaskBadge, { story: { kind: "code" } }))).toBe("");
  });
});

/** renderToStaticMarkup reads zustand's server snapshot, i.e. the initial state. */
const setStore = (patch: Partial<ReturnType<typeof useStore.getState>>) =>
  Object.assign(useStore.getInitialState(), patch);

describe("target branch badge", () => {
  const epicOf = (over: Partial<Epic> = {}): Epic => ({
    id: "e1",
    title: "Proto",
    description: "",
    goal: "",
    in_scope: "",
    out_of_scope: "",
    done_criterion: "",
    status: "active",
    state: null,
    is_maintenance: false,
    projects: [],
    story_count: 1,
    done_count: 0,
    waiting_count: 0,
    target_branch: null,
    verify_command: null,
    ...over,
  });
  const storyIn = (over: Partial<Story> = {}): Story =>
    ({ id: "s1", title: "Card", status: "backlog", depends_on: [], epic_id: "e1", ...over }) as Story;

  it("renders on the epic panel and on its cards, not without a target", () => {
    const target = epicOf({ target_branch: "proto/x" });
    setStore({ epics: [target], stories: [storyIn()], projects: [] });
    const card = () =>
      renderToStaticMarkup(
        createElement(StoryCard, { story: storyIn(), blockedBy: [], projectFilter: null }),
      );
    expect(card()).toContain("proto/x");
    const panel = renderToStaticMarkup(createElement(EpicScopePanel, { epic: target }));
    expect(panel).toContain("proto/x");
    expect(panel).toContain("Sync main");
    expect(panel).toContain("Promote");
    expect(panel).toContain("Abandon");

    setStore({ epics: [epicOf()] });
    expect(card()).not.toContain("proto/");
  });

  it("shows the land wait on a landing card only", () => {
    setStore({ epics: [], stories: [], projects: [] });
    const card = (status: Story["status"], land_wait: string | null) =>
      renderToStaticMarkup(
        createElement(StoryCard, {
          story: { ...storyIn(), status, land_wait },
          blockedBy: [],
          projectFilter: null,
        }),
      );
    const text = "waiting: cannot check the commits";
    expect(card("landing", text)).toContain(`title="${text}"`);
    expect(card("landing", text)).toContain("text-amber-400");
    expect(card("landing", null)).not.toContain(text);
    expect(card("done", text)).not.toContain(text);
  });

  it("renders the verify command input with the project default as placeholder", () => {
    const target = epicOf({ target_branch: "proto/x" });
    setStore({ epics: [target], stories: [], projects: [] });
    const html = renderToStaticMarkup(createElement(EpicScopePanel, { epic: target }));
    expect(html).toContain("verify command");
    expect(html).toContain('placeholder="project default"');
    const set = epicOf({ target_branch: "proto/x", verify_command: "sh t.sh a" });
    expect(renderToStaticMarkup(createElement(EpicScopePanel, { epic: set }))).toContain(
      'value="sh t.sh a"',
    );
  });

  it("leaves a null-target epic panel exactly as before", () => {
    const html = renderToStaticMarkup(createElement(EpicScopePanel, { epic: epicOf() }));
    expect(html).toBe(
      '<div class="mb-3 rounded-xl border border-zinc-800/80 bg-zinc-900/40 p-3 text-xs">' +
        '<div class="flex items-center gap-2"><span class="font-medium text-zinc-200">◆ Proto</span>' +
        '<span class="rounded bg-zinc-800 px-1.5 py-0.5 text-[10px] text-zinc-400">active</span></div>' +
        '<p class="mt-2 text-zinc-500">This epic has no scope yet.</p></div>',
    );
  });

  it("locks the edit field once a story has a base_ref", () => {
    const target = epicOf({ target_branch: "proto/x" });
    setStore({ epics: [target], stories: [storyIn({ base_ref: "abc" })], projects: [] });
    const html = renderToStaticMarkup(createElement(EpicScopePanel, { epic: target }));
    expect(html).toMatch(/<input[^>]*disabled=""/);
  });

  it("links to an open promote story instead of Promote", () => {
    const target = epicOf({ target_branch: "proto/x" });
    setStore({
      epics: [target],
      stories: [storyIn({ id: "p1", promote_of_epic: "e1" })],
      projects: [],
    });
    const html = renderToStaticMarkup(createElement(EpicScopePanel, { epic: target }));
    expect(html).toContain("Promote story");
  });

  it("abandon makes no call when the confirm is cancelled", () => {
    const abandon = vi.fn(async () => {});
    vi.stubGlobal("window", { confirm: () => false });
    abandonAfterConfirm({ id: "e1", target_branch: "proto/x" }, abandon);
    expect(abandon).not.toHaveBeenCalled();
    vi.stubGlobal("window", { confirm: () => true });
    abandonAfterConfirm({ id: "e1", target_branch: "proto/x" }, abandon);
    expect(abandon).toHaveBeenCalledWith("e1");
    vi.unstubAllGlobals();
  });
});
