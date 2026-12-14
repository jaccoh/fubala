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

  it("renders an unknown kind generically", () => {
    const html = render(resp("owner", [item({ kind: "future_kind", title: "T9", action: "do it" })]));
    expect(html).toContain("future_kind");
    expect(html).toContain("T9");
    expect(html).toContain("do it");
  });

  it("shows Nothing waits for no items", () => {
    expect(render(resp("owner", []))).toContain("Nothing waits");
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
