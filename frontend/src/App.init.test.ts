import React, { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/utils/softDing", () => ({ playReviewDing: vi.fn() }));

class FakeEventSource {
  static instances: FakeEventSource[] = [];
  constructor() {
    FakeEventSource.instances.push(this);
  }
  addEventListener(): void {}
  removeEventListener(): void {}
  close(): void {}
}

function response(status: number): Response {
  return {
    ok: false,
    status,
    statusText: "Error",
    json: async () => ({ detail: `status ${status}` }),
    text: async () => "",
  } as unknown as Response;
}

let useStore = (await import("@/store")).useStore;

beforeEach(async () => {
  vi.resetModules();
  useStore = (await import("@/store")).useStore;
  FakeEventSource.instances = [];
  vi.stubGlobal("EventSource", FakeEventSource);
  vi.stubGlobal("window", { location: { reload: vi.fn() }, history: {}, addEventListener: () => {} });
  vi.stubGlobal("document", {
    location: { pathname: "/", search: "", href: "http://x/" },
    addEventListener: () => {},
    removeEventListener: () => {},
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("init with 401s", () => {
  it("every call 401: init rejects and the gate replaces the board", async () => {
    vi.stubGlobal("fetch", async () => response(401));
    await expect(useStore.getState().init()).rejects.toBeDefined();
    expect(useStore.getState().authRequired).toBe(true);
    expect(FakeEventSource.instances).toHaveLength(0);
    // zustand renders the *initial* state on the server; read the live state instead
    vi.spyOn(React, "useSyncExternalStore").mockImplementation((_sub, getSnapshot) => getSnapshot());
    const App = (await import("@/App")).default;
    const html = renderToStaticMarkup(createElement(App));
    expect(html).not.toContain("Story board");
    expect(html).not.toContain("New project");
  });

  it("a 401 that is not the first rejection still sets authRequired", async () => {
    vi.stubGlobal("fetch", async (input: string | URL | Request) =>
      response(String(input).endsWith("/providers/limits") ? 401 : 500),
    );
    await expect(useStore.getState().init()).rejects.toBeDefined();
    expect(useStore.getState().authRequired).toBe(true);
  });
});
