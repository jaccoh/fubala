/**
 * Intake triage: api endpoints (real api, stubbed fetch), pure helpers, the
 * decline form markup, and the store actions (mocked api).
 */
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { columnForStatus } from "@/components/boardColumns";
import {
  DeclineForm,
  acceptEdits,
  canSubmitDecline,
  triageBy,
} from "@/components/IntakeTriage";
import { useStore } from "@/store";
import type { Story } from "@/types";

vi.mock("@/api", async () => {
  const actual = await vi.importActual<typeof import("@/api")>("@/api");
  return {
    ...actual,
    api: {
      ...actual.api,
      acceptStory: vi.fn(),
      declineStory: vi.fn(),
      mergeIntoStory: vi.fn(),
      getStory: vi.fn(),
    },
    realApi: actual.api,
  };
});
vi.mock("@/utils/softDing", () => ({ playReviewDing: vi.fn() }));

import * as apiModule from "@/api";

const real = (apiModule as unknown as { realApi: typeof apiModule.api }).realApi;

const story = {
  id: "s1",
  title: "Filed",
  description: "d",
  acceptance: "a",
  status: "unrefined",
} as Story;

afterEach(() => vi.unstubAllGlobals());

describe("api triage calls", () => {
  it("POST accept / decline / merge_into with by in the body", async () => {
    const fetchMock = vi.fn().mockImplementation(async () =>
      new Response(JSON.stringify(story), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);
    await real.acceptStory("s1", "coord", { title: "T" });
    await real.declineStory("s1", "coord", "dup");
    await real.mergeIntoStory("s1", "coord", "s2");
    const calls = fetchMock.mock.calls.map(([url, init]) => ({
      url: String(url),
      method: init.method,
      body: JSON.parse(init.body),
    }));
    expect(calls[0].url).toMatch(/\/stories\/s1\/accept$/);
    expect(calls[0].body).toEqual({ by: "coord", title: "T" });
    expect(calls[1].url).toMatch(/\/stories\/s1\/decline$/);
    expect(calls[1].body).toEqual({ by: "coord", reason: "dup" });
    expect(calls[2].url).toMatch(/\/stories\/s1\/merge_into$/);
    expect(calls[2].body).toEqual({ by: "coord", target: "s2" });
    for (const c of calls) expect(c.method).toBe("POST");
  });
});

describe("helpers", () => {
  it("triageBy trims the coordinator and falls back to local", () => {
    expect(triageBy({ coordinator: "  claude-coord " })).toBe("claude-coord");
    expect(triageBy({ coordinator: null })).toBe("local");
    expect(triageBy({ coordinator: "  " })).toBe("local");
    expect(triageBy(undefined)).toBe("local");
  });

  it("canSubmitDecline needs a non-blank reason", () => {
    expect(canSubmitDecline("")).toBe(false);
    expect(canSubmitDecline("   ")).toBe(false);
    expect(canSubmitDecline("dup")).toBe(true);
  });

  it("acceptEdits keeps only non-blank changed fields", () => {
    expect(
      acceptEdits(story, { title: "New", description: "d", acceptance: "  " }),
    ).toEqual({ title: "New" });
    expect(acceptEdits(story, { title: "", description: "", acceptance: "" })).toEqual({});
  });

  it("decline form submit is disabled with an empty reason", () => {
    const render = (reason: string) =>
      renderToStaticMarkup(
        createElement(DeclineForm, {
          reason,
          onReason: () => {},
          onSubmit: () => {},
          onCancel: () => {},
        }),
      );
    expect(render("")).toMatch(/<button[^>]*disabled=""[^>]*>Decline/);
    expect(render("dup")).not.toContain('disabled=""');
  });
});

describe("store triage actions", () => {
  beforeEach(() => {
    useStore.setState({ stories: [story], openStoryId: null });
    vi.mocked(apiModule.api.acceptStory).mockReset();
  });

  it("accept moves the story out of Intake into Backlog", async () => {
    vi.mocked(apiModule.api.acceptStory).mockResolvedValue({
      ...story,
      status: "backlog",
    });
    await useStore.getState().acceptStory("s1", "coord");
    const stories = useStore.getState().stories;
    expect(stories).toHaveLength(1);
    expect(columnForStatus(stories[0].status).status).toBe("backlog");
    expect(stories.filter((s) => s.status === "unrefined")).toHaveLength(0);
  });

  it("rethrows the API refusal message", async () => {
    vi.mocked(apiModule.api.acceptStory).mockRejectedValue(
      new Error("only the project coordinator can triage this story"),
    );
    await expect(useStore.getState().acceptStory("s1", "x")).rejects.toThrow(
      "only the project coordinator can triage this story",
    );
  });
});
