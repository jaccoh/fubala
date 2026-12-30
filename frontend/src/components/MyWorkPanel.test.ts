/** My work panel tests (node env, static markup of the pure pieces). */
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";

import { api } from "@/api";
import { MyWorkView } from "@/components/MyWorkPanel";
import type { MyWorkItem, MyWorkResponse } from "@/types";

const item = (over: Partial<MyWorkItem> = {}): MyWorkItem => ({
  kind: "review",
  story_id: null,
  epic_id: null,
  target_branch: null,
  batch_id: null,
  project_id: null,
  project: "fubala",
  title: "Item",
  since: null,
  age_h: 5,
  stale: false,
  action: "approve",
  link: "/stories/1",
  detail: null,
  stage: null,
  waiting_on: null,
  ...over,
});

const resp = (view: string, items: MyWorkItem[]): MyWorkResponse => ({
  as: "x",
  view,
  generated_at: "2026-01-01T00:00:00Z",
  items,
});

const render = (data: MyWorkResponse | null, error: string | null = null) =>
  renderToStaticMarkup(createElement(MyWorkView, { data, error }));

afterEach(() => vi.unstubAllGlobals());

describe("MyWorkView", () => {
  it("titles a coordinator view My work and keeps server order", () => {
    const html = render(resp("coordinator", [item({ title: "Bravo" }), item({ title: "Alpha" })]));
    expect(html).toContain("My work");
    expect(html.indexOf("Bravo")).toBeGreaterThan(-1);
    expect(html.indexOf("Bravo")).toBeLessThan(html.indexOf("Alpha"));
  });

  it("titles an owner view Waiting on you", () => {
    expect(render(resp("owner", [item()]))).toContain("Waiting on you");
  });

  it("shows stale and the owner_wait question", () => {
    const html = render(
      resp("owner", [
        item({ stale: true }),
        item({ kind: "owner_wait", detail: "Which db?" }),
      ]),
    );
    expect(html).toContain("stale");
    expect(html).toContain("Which db?");
  });

  it("shows the label and the sentences of doubtful facts", () => {
    const html = render(
      resp("coordinator", [
        item({ kind: "doubtful_facts", link: "", detail: "m-1 Story ab was superseded." }),
      ]),
    );
    expect(html).toContain("Doubtful facts");
    expect(html).toContain("m-1 Story ab was superseded.");
  });

  it("renders an unknown kind generically", () => {
    const html = render(resp("owner", [item({ kind: "future_kind", title: "T9", action: "do it" })]));
    expect(html).toContain("future_kind");
    expect(html).toContain("T9");
    expect(html).toContain("do it");
  });

  it("lists memory candidates with a link to their source story", () => {
    const facts = [
      { id: "m-1", kind: "lesson", text: "Stream exports", story_id: "s9" },
      { id: "m-2", kind: "fact", text: "No source", story_id: null },
    ];
    const html = render(resp("coordinator", [item({ kind: "memory_candidates", facts })]));
    expect(html).toContain("Stream exports");
    expect(html).toContain("No source");
    expect(html.match(/source story/g)).toHaveLength(1);
    expect(html).toContain("/board?story=s9");
  });

  it("shows a memory question with both quotes and dates", () => {
    const rule = { kind: "owner_rule", story_id: null, source: "chat" };
    const facts = [
      { ...rule, id: "m-1", text: "Weekdays only", date: "2026-12-01", quote: "nooit vrijdag" },
      { ...rule, id: "m-2", text: "Weekends too", date: "2026-12-02", quote: "weekend mag" },
    ];
    const html = render(resp("owner", [item({ kind: "memory_question", link: null, facts })]));
    expect(html).toContain("Question");
    for (const shown of ["nooit vrijdag", "weekend mag", "2026-12-01", "2026-12-02", "m-2"]) {
      expect(html).toContain(shown);
    }
  });

  it("links every story of a proposed lesson", () => {
    const facts = [
      { id: "m-1", kind: "lesson", text: "Stream", story_id: "s1", story_ids: ["s1", "s2", "s3"] },
    ];
    const html = render(resp("coordinator", [item({ kind: "memory_candidates", facts })]));
    expect(html.match(/source story/g)).toHaveLength(3);
  });

  it("shows Nothing waits for no items", () => {
    expect(render(resp("owner", []))).toContain("Nothing waits");
  });

  it("shows your asks and finished asks also without items", () => {
    const ask = {
      kind: "story" as const,
      id: "s1",
      title: "Shadow ask",
      state: "shadow" as const,
      state_since: "2026-01-01T00:00:00Z",
      state_detail: "in production, still in shadow since 2026-01-01",
      idle_days: 9,
    };
    const html = render({
      ...resp("owner", []),
      your_asks: [ask],
      finished_asks: [{ ...ask, id: "s2", title: "Done ask", state: "live", state_detail: null }],
    });
    expect(html).toContain("still in shadow since 2026-01-01");
    expect(html).toContain("idle 9d");
    expect(html.indexOf("Finished asks")).toBeLessThan(html.indexOf("Done ask"));
  });

  it("shows the error message", () => {
    expect(render(null, "unknown name 'x'")).toContain("unknown name &#x27;x&#x27;");
  });
});

describe("api.myWork", () => {
  it("throws the server detail on 404", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ detail: "unknown name 'x'" }), { status: 404 })),
    );
    await expect(api.myWork("x")).rejects.toThrow("unknown name 'x'");
  });
});
