import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { startUrlSync, type UrlSyncStore, type UrlSyncWindow } from "@/urlSync";

vi.mock("@/utils/softDing", () => ({ playReviewDing: vi.fn() }));

class FakeEventSource {
  addEventListener(): void {}
  removeEventListener(): void {}
  close(): void {}
}

let useStore = (await import("@/store")).useStore;

function fakeWindow(path = "/"): UrlSyncWindow & {
  history: { pushState: ReturnType<typeof vi.fn>; replaceState: ReturnType<typeof vi.fn> };
  location: { pathname: string; search: string };
  listeners: number;
} {
  const [pathname, search = ""] = path.split("?");
  const win = {
    history: { pushState: vi.fn(), replaceState: vi.fn() },
    location: { pathname, search: search ? `?${search}` : "" },
    listeners: 0,
    addEventListener: () => {
      win.listeners++;
    },
    removeEventListener: () => {
      win.listeners--;
    },
  };
  return win;
}

function response(status: number, body: unknown): Response {
  return {
    ok: status < 400,
    status,
    statusText: status === 200 ? "OK" : "Error",
    json: async () => (status < 400 ? body : { detail: `status ${status}` }),
    text: async () => "",
  } as unknown as Response;
}

function bodyFor(url: string): unknown {
  if (url.endsWith("/models")) return { default_model: "m", providers: [] };
  if (url.endsWith("/settings")) return {};
  if (/\/stories(\?|$)/.test(url)) return [{ id: "s1", status: "backlog" }];
  if (/\/stories\/s1/.test(url)) return { id: "s1", events: [], status: "backlog" };
  return [];
}

function stubFetch(failing: string[] = []): void {
  vi.stubGlobal("fetch", async (input: string | URL | Request) => {
    const url = String(input);
    if (failing.some((f) => url.includes(f))) return response(500, null);
    return response(200, bodyFor(url));
  });
}

function stubStore(urlRestored: boolean) {
  let state = {
    view: "board",
    urlRestored,
    openStoryId: null as string | null,
    projectFilter: null as string | null,
    epicFilter: null as string | null,
    applyLocation: async () => {},
  };
  const listeners = new Set<() => void>();
  const store: UrlSyncStore & { setState: (p: Partial<typeof state>) => void } = {
    getState: () => state,
    setState: (p) => {
      state = { ...state, ...p };
      [...listeners].forEach((l) => l());
    },
    subscribe: (l) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
  };
  return store;
}

beforeEach(async () => {
  vi.resetModules();
  useStore = (await import("@/store")).useStore;
  vi.stubGlobal("EventSource", FakeEventSource);
  vi.stubGlobal("window", { location: { reload: vi.fn() } });
  vi.stubGlobal("document", { location: { pathname: "/", search: "", href: "http://x/" } });
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("startUrlSync gating (store stub)", () => {
  it("(i) waits for urlRestored, then installs exactly once", () => {
    const store = stubStore(false);
    const win = fakeWindow("/");
    startUrlSync(store, win);
    expect(win.history.replaceState).not.toHaveBeenCalled();
    expect(win.listeners).toBe(0);
    store.setState({ urlRestored: true });
    expect(win.history.replaceState).toHaveBeenCalledTimes(1);
    expect(win.history.replaceState).toHaveBeenCalledWith(null, "", "/board");
    store.setState({ projectFilter: "p" });
    store.setState({ urlRestored: true });
    expect(win.listeners).toBe(1);
  });

  it("(ii) installs at once when urlRestored is already true", () => {
    const win = fakeWindow("/");
    startUrlSync(stubStore(true), win);
    expect(win.history.replaceState).toHaveBeenCalledWith(null, "", "/board");
  });

  it("(iii) writes nothing after unsubscribe", () => {
    const store = stubStore(true);
    const win = fakeWindow("/board");
    const stop = startUrlSync(store, win);
    store.setState({ view: "settings" });
    expect(win.history.pushState).toHaveBeenCalledTimes(1);
    stop();
    store.setState({ view: "projects" });
    expect(win.history.pushState).toHaveBeenCalledTimes(1);
    expect(win.listeners).toBe(0);
  });

  it("unsubscribe before restore never installs", () => {
    const store = stubStore(false);
    const win = fakeWindow("/");
    startUrlSync(store, win)();
    store.setState({ urlRestored: true });
    expect(win.history.replaceState).not.toHaveBeenCalled();
  });
});

describe("startUrlSync with the real store and init", () => {
  it('"/" -> "/board" after a successful init', async () => {
    stubFetch();
    const win = fakeWindow("/");
    startUrlSync(useStore, win);
    await useStore.getState().init();
    expect(win.history.replaceState).toHaveBeenCalledWith(null, "", "/board");
  });

  it("a failing providers/limits still gives /board, view and story sync", async () => {
    stubFetch(["/providers/limits"]);
    const win = fakeWindow("/");
    startUrlSync(useStore, win);
    await useStore.getState().init();
    expect(win.history.replaceState).toHaveBeenCalledWith(null, "", "/board");
    expect(useStore.getState().initErrors.map((e) => e.part)).toEqual(["providers/limits"]);
    useStore.getState().setView("settings");
    expect(win.history.pushState).toHaveBeenCalledWith(null, "", "/settings");
    useStore.getState().setView("board");
    await useStore.getState().openStory("s1");
    expect(win.history.replaceState).toHaveBeenLastCalledWith(null, "", "/board?story=s1");
  });
});
