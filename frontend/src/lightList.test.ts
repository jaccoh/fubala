/**
 * The board on the light story list (GET /stories?view=light): rows as the
 * server sends them (null fields left out, no long texts), taken through the
 * real api and store. No jsdom: static markup and store state.
 */
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "@/api";
import { BoardView } from "@/components/BoardView";
import { AcceptFields, loadAccept } from "@/components/IntakeTriage";
import { StoryDetail, panelStory } from "@/components/StoryDetail";
import { StoryForm } from "@/components/story/StoryForm";
import { useStore } from "@/store";
import type { Story, StoryDetail as Detail } from "@/types";

vi.mock("@/utils/softDing", () => ({ playReviewDing: vi.fn() }));

type Listener = (event: { data: string }) => void;
const listeners = new Map<string, Listener>();
class FakeEventSource {
  onopen: (() => void) | null = null;
  addEventListener(kind: string, fn: Listener): void {
    listeners.set(kind, fn);
  }
}

const row = (id: string, over: Partial<Story> = {}) => ({
  id,
  title: `Title ${id}`,
  status: "backlog",
  kind: "code",
  depends_on: [],
  created_by: "local",
  priority: "normal",
  execution: "internal",
  created_at: "2026-01-01T00:00:00+00:00",
  updated_at: "2026-01-01T00:00:00+00:00",
  ...over,
});

const rows = [
  row("a", { epic_id: "e1", project_id: "p1" }),
  row("b", { epic_id: "e2", project_id: "p1", depends_on: ["a"] }),
  row("c", { status: "done", project_id: "p2", merged_state: "yes" }),
  row("d", { status: "done", project_id: "p2", merged_state: "no" }),
  row("r", { status: "human_review", base_ref: "abc", ai_verdict: "approved" }),
];

const detailOf = (over: Partial<Detail> = {}): Detail =>
  ({
    ...row("r", { status: "human_review", base_ref: "abc" }),
    spec: "THE-SPEC",
    spec_version: 1,
    ai_review: "THE-REVIEW",
    description: "THE-DESCRIPTION",
    acceptance: "THE-ACCEPTANCE",
    verify_result: { passed: true, command: "t", attempts: 1, output: "" },
    error: null,
    events: [],
    notes: [],
    code_diff: null,
    evidence: null,
    ...over,
  }) as unknown as Detail;

/** Server rendering reads zustand's initial state. */
const snapshot = () => Object.assign(useStore.getInitialState(), useStore.getState());

const respond = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

let detail: Detail;
const fetchMock = vi.fn();

beforeEach(async () => {
  detail = detailOf();
  fetchMock.mockReset().mockImplementation(async (url: string) => {
    if (url.endsWith("/stories?view=light")) return respond(rows);
    if (url.endsWith("/stories/r")) return respond(detail);
    return respond([]);
  });
  vi.stubGlobal("fetch", fetchMock);
  useStore.setState({
    stories: [],
    openStoryId: null,
    storyDetail: null,
    storyDetailError: null,
    epicFilter: null,
    projectFilter: null,
    mergedFilter: null,
  });
  await useStore.getState().refreshStories();
});

afterEach(() => {
  useStore.getState().closeStory();
  vi.unstubAllGlobals();
});

function board(): string {
  snapshot();
  return renderToStaticMarkup(createElement(BoardView));
}
const shown = (html: string) => rows.map((r) => r.id).filter((id) => html.includes(`Title ${id}`));

describe("board on light rows", () => {
  it("asks for the light list and fills the omitted null fields", () => {
    const a = useStore.getState().stories.find((s) => s.id === "c");
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/stories\?view=light$/);
    expect(a?.epic_id).toBeNull();
    expect(a?.error).toBeNull();
  });

  it("renders cards and column counts", () => {
    const html = board();
    expect(shown(html)).toEqual(["a", "b", "c", "d", "r"]);
    expect(html).toContain("blocked by 1: Title a");
    const counts = [...html.matchAll(/<span class="ml-auto text-xs text-zinc-500">(\d+)</g)];
    expect(counts.map((m) => Number(m[1])).reduce((x, y) => x + y, 0)).toBe(rows.length);
    expect(counts.map((m) => m[1])).toContain("2");
  });

  it("filters by epic, project and merged state", () => {
    useStore.setState({ epicFilter: "e1" });
    expect(shown(board())).toEqual(["a"]);
    useStore.setState({ epicFilter: null, projectFilter: "p2" });
    expect(shown(board())).toEqual(["c", "d"]);
    useStore.setState({ projectFilter: null, mergedFilter: "unmerged" });
    expect(shown(board())).toEqual(["d"]);
  });

  it("offers the other stories in the dependency picker", () => {
    const stories = useStore.getState().stories;
    const html = renderToStaticMarkup(
      createElement(StoryForm, {
        live: stories[1],
        epics: [],
        stories,
        projects: [],
        patchStory: () => {},
      }),
    );
    expect(html).toContain("Title c (done)");
    expect(html).not.toContain('<option value="a">');
    expect(html).not.toContain('<option value="b">');
  });
});

describe("story panel on light rows", () => {
  const panel = () => {
    snapshot();
    return renderToStaticMarkup(createElement(StoryDetail));
  };
  const approve = (html: string) => {
    const button = html.match(/<button[^>]*>✓ Approve[^<]*<\/button>/)?.[0];
    if (!button) throw new Error("no Approve button in the story panel");
    return button;
  };

  it("disables Approve and shows a loading line until the detail is there", () => {
    useStore.setState({ openStoryId: "r" });
    const html = panel();
    expect(html).toContain("Loading story…");
    expect(approve(html)).toContain('disabled=""');
  });

  it("shows the long texts from the detail and keeps them after an SSE event", async () => {
    await useStore.getState().openStory("r");
    vi.stubGlobal("EventSource", FakeEventSource);
    useStore.getState().connectBoard();
    const check = () => {
      const html = panel();
      for (const text of ["THE-SPEC", "THE-REVIEW", "THE-DESCRIPTION", "THE-ACCEPTANCE"]) {
        expect(html).toContain(text);
      }
      expect(html).not.toContain("Loading story…");
      expect(approve(html)).not.toContain('disabled=""');
    };
    check();

    // even a full event never reaches the list with its long texts
    listeners.get("story")?.({
      data: JSON.stringify({
        story: { ...row("r", { status: "human_review", base_ref: "abc" }), spec: "OTHER" },
      }),
    });
    expect(useStore.getState().stories.find((s) => s.id === "r")).not.toHaveProperty("spec");
    check();
  });

  it("shows an error line when the detail fails", async () => {
    fetchMock.mockImplementation(async () => respond({ detail: "boom" }, 500));
    await useStore.getState().openStory("r");
    const html = panel();
    expect(html).toContain("Could not load the story: boom");
    expect(approve(html)).toContain('disabled=""');
  });

  it("renders the story form only once the detail is there", async () => {
    useStore.setState({ openStoryId: "a" });
    expect(panel()).not.toContain("+ add dependency");

    fetchMock.mockImplementation(async () => respond({ detail: "boom" }, 500));
    await useStore.getState().openStory("a");
    expect(panel()).not.toContain("+ add dependency");

    detail = detailOf({ id: "a", status: "backlog", refs: ["p:docs/x.md"] });
    fetchMock.mockImplementation(async () => respond(detail));
    await useStore.getState().openStory("a");
    expect(panel()).toContain("+ add dependency");
    expect(panel()).toContain("p:docs/x.md");
  });

  it("takes error from the detail unless the row is newer", () => {
    const full = detailOf({ error: "full error" });
    const cut = { ...useStore.getState().stories[0], id: "r", error: "full" };
    expect(panelStory(full, cut)?.error).toBe("full error");
    expect(
      panelStory(full, { ...cut, updated_at: "2026-01-02T00:00:00+00:00" })?.error,
    ).toBe("full");
  });
});

describe("intake accept on a light row", () => {
  it("shows the fetched description and acceptance", async () => {
    const { story, form } = await loadAccept("r");
    const html = renderToStaticMarkup(
      createElement(AcceptFields, {
        form,
        onForm: () => {},
        onSubmit: () => {},
        onCancel: () => {},
      }),
    );
    expect(story.description).toBe("THE-DESCRIPTION");
    expect(html).toContain("THE-DESCRIPTION");
    expect(html).toContain("THE-ACCEPTANCE");
  });

  it("rejects when the story cannot be fetched", async () => {
    vi.spyOn(api, "getStory").mockRejectedValueOnce(new Error("gone"));
    await expect(loadAccept("r")).rejects.toThrow("gone");
  });
});
