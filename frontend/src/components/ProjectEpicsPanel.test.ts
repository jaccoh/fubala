import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createElement, type ReactElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { api } from "@/api";
import { ProjectEpicsList, ProjectEpicsPanel, applyRank, runEpicAction } from "@/components/ProjectEpicsPanel";
import type { ProjectEpicList, ProjectEpicRow } from "@/types";

// Minimal hook harness: the node env has no DOM, so while `harness.on` the three hooks the panel
// uses are slot-indexed fakes; otherwise they are the real React hooks.
const harness = vi.hoisted(() => ({ on: false, cursor: 0, slots: [] as unknown[] }));
vi.mock("react", async (orig) => {
  const real = await orig<typeof import("react")>();
  const same = (a: unknown[] | undefined, b: unknown[] | undefined) =>
    !!a && !!b && a.length === b.length && a.every((x, i) => Object.is(x, b[i]));
  type Memo = { deps: unknown[]; value: unknown };
  return {
    ...real,
    useState: (init: unknown) => {
      if (!harness.on) return real.useState(init);
      const i = harness.cursor++;
      if (!(i in harness.slots)) harness.slots[i] = init;
      return [harness.slots[i], (v: unknown) => void (harness.slots[i] = v)];
    },
    useCallback: (fn: unknown, deps: unknown[]) => {
      if (!harness.on) return real.useCallback(fn as () => void, deps);
      const i = harness.cursor++;
      const m = harness.slots[i] as Memo | undefined;
      if (m && same(m.deps, deps)) return m.value;
      harness.slots[i] = { deps, value: fn };
      return fn;
    },
    useEffect: (fn: () => void, deps: unknown[]) => {
      if (!harness.on) return real.useEffect(fn, deps);
      const i = harness.cursor++;
      const m = harness.slots[i] as Memo | undefined;
      if (m && same(m.deps, deps)) return;
      harness.slots[i] = { deps, value: undefined };
      fn();
    },
  };
});

const row = (over: Partial<ProjectEpicRow>): ProjectEpicRow => ({
  id: "e",
  title: "T",
  status: "open",
  state: "active",
  rank: 1,
  is_maintenance: false,
  counts: { total: 9, done: 4, in_flight: 3, backlog: 2, failed: 1 },
  ready_to_close: false,
  ...over,
});

const list = (over: Partial<ProjectEpicList>): ProjectEpicList => ({
  active_limit: 3,
  active_count: 2,
  next_planned: null,
  epics: [],
  ...over,
});

const render = (data: ProjectEpicList, error: string | null = null) =>
  renderToStaticMarkup(
    createElement(ProjectEpicsList, { data, error, onActivate: () => {}, onClose: () => {} }),
  );

afterEach(() => vi.unstubAllGlobals());

describe("ProjectEpicsList", () => {
  it("renders in the given order with all five counts", () => {
    const html = render(
      list({
        epics: [row({ id: "1", title: "Zeta" }), row({ id: "2", title: "Alpha" }), row({ id: "3", title: "Mid" })],
      }),
    );
    expect(html.indexOf("Zeta")).toBeLessThan(html.indexOf("Alpha"));
    expect(html.indexOf("Alpha")).toBeLessThan(html.indexOf("Mid"));
    expect(html).toContain("Active 2/3");
    for (const s of ["done 4/9", "in flight 3", "backlog 2", "failed 1"]) expect(html).toContain(s);
  });

  it("shows the badge and next offer without calling fetch", () => {
    const f = vi.fn();
    vi.stubGlobal("fetch", f);
    const html = render(
      list({
        epics: [row({ ready_to_close: true })],
        next_planned: { id: "n", title: "Up next" },
      }),
    );
    expect(html).toContain("ready to close");
    expect(html).toContain("Next: Up next");
    expect(html.match(/Activate/g)).toHaveLength(1);
    expect(f).not.toHaveBeenCalled();
  });

  it("maintenance row is standing with no buttons", () => {
    const html = render(list({ epics: [row({ is_maintenance: true, state: "active" })] }));
    expect(html).toContain("standing");
    expect(html).not.toContain("<button");
  });

  it("planned has Activate, active has Close", () => {
    const html = render(list({ epics: [row({ state: "planned" }), row({ id: "b", state: "active" })] }));
    expect(html).toContain("Activate");
    expect(html).toContain("Close");
  });
});

describe("runEpicAction", () => {
  it("POSTs and returns the 409 reason unchanged", async () => {
    const msg = "project X is at its limit...";
    const f = vi.fn(async () => new Response(JSON.stringify({ detail: msg }), { status: 409 }));
    vi.stubGlobal("fetch", f);
    const r = await runEpicAction(() => api.activateEpic("abc"));
    expect(r.error).toBe(msg);
    const [url, init] = f.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/api/v1/epics/abc/activate");
    expect(init.method).toBe("POST");
    expect(render(list({}), r.error)).toContain(msg);
  });

  it("returns {error:null} on success", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", { status: 200 })));
    expect(await runEpicAction(() => api.activateEpic("abc"))).toEqual({ error: null });
  });
});

describe("ProjectEpicsPanel actions", () => {
  beforeEach(() => {
    harness.on = true;
    harness.slots = [];
  });
  afterEach(() => {
    harness.on = false;
    harness.slots = [];
  });

  const settle = () => new Promise((r) => setTimeout(r, 0));
  const renderPanel = () => {
    harness.cursor = 0;
    const el = ProjectEpicsPanel({ projectId: "p" }) as ReactElement<
      React.ComponentProps<typeof ProjectEpicsList>
    > | null;
    return el?.props;
  };
  const scenario = async (activate: Response) => {
    const planned = list({ epics: [row({ id: "e1", state: "planned" })] });
    const f = vi.fn(async (_url: string, init?: RequestInit) =>
      init?.method === "POST" ? activate : new Response(JSON.stringify(planned), { status: 200 }),
    );
    vi.stubGlobal("fetch", f);
    renderPanel();
    await settle();
    const props = renderPanel()!;
    props.onActivate("e1");
    await settle();
    const after = renderPanel()!;
    const calls = f.mock.calls as unknown as [string, RequestInit | undefined][];
    const gets = calls.filter(([u, i]) => i?.method !== "POST" && u === "/api/v1/projects/p/epics");
    const posts = calls.filter(([u, i]) => i?.method === "POST" && u === "/api/v1/epics/e1/activate");
    return { after, gets, posts };
  };

  it("a successful activate reloads the epic list", async () => {
    const { after, gets, posts } = await scenario(new Response("{}", { status: 200 }));
    expect(gets).toHaveLength(2);
    expect(posts).toHaveLength(1);
    expect(after.error).toBeNull();
  });

  it("a refused activate shows the reason and does not reload", async () => {
    const { after, gets, posts } = await scenario(
      new Response(JSON.stringify({ detail: "at limit" }), { status: 409 }),
    );
    expect(gets).toHaveLength(1);
    expect(posts).toHaveLength(1);
    expect(after.error).toBe("at limit");
    expect(render(after.data, after.error)).toContain("at limit");
  });
});

// The node env has no DOM, so no browser drag runs: the real handlers are taken from the element
// tree returned by ProjectEpicsList and invoked with a fake event and a map-backed dataTransfer.
type Props = Record<string, unknown> & { children?: unknown };
const walk = (node: unknown, out: { type: unknown; props: Props }[] = []) => {
  if (Array.isArray(node)) node.forEach((n) => walk(n, out));
  else if (node && typeof node === "object" && "props" in node) {
    const el = node as ReactElement<Props>;
    out.push({ type: el.type, props: el.props });
    walk(el.props.children, out);
  }
  return out;
};
const tree = (data: ProjectEpicList, onRank: (id: string, rank: number) => void) => {
  const els = walk(ProjectEpicsList({ data, error: null, onActivate: () => {}, onClose: () => {}, onRank }));
  const lis = els.filter((e) => e.type === "li");
  const li = (n: number) => lis[n].props as Record<string, (ev: unknown) => void> & Props;
  return { els, lis, li };
};
const fakeEvent = (store: Map<string, string>) => ({
  preventDefault: vi.fn(),
  dataTransfer: {
    setData: (k: string, v: string) => void store.set(k, v),
    getData: (k: string) => store.get(k) ?? "",
  },
});
const three = () =>
  list({ epics: [row({ id: "e1", title: "One" }), row({ id: "e2", title: "Two" }), row({ id: "e3", title: "Three" })] });
const reply = (ids: string[]) =>
  list({ epics: ids.map((id) => row({ id, title: `T-${id}` })) });
const order = (html: string, ids: string[]) => ids.map((id) => html.indexOf(`T-${id}`));

describe("epic ranking wiring", () => {
  it("drop of e3 on e1 ranks 1, PUTs and renders the new order", async () => {
    const onRank = vi.fn();
    const prev = list({ epics: ["e1", "e2", "e3"].map((id) => row({ id, title: `T-${id}` })) });
    const { li } = tree(prev, onRank);
    const store = new Map<string, string>();
    const ev = fakeEvent(store);
    li(2).onDragStart(ev);
    li(0).onDrop(ev);
    expect(ev.preventDefault).toHaveBeenCalled();
    expect(onRank).toHaveBeenCalledWith("e3", 1);

    const f = vi.fn(async () => new Response(JSON.stringify(reply(["e3", "e1", "e2"])), { status: 200 }));
    vi.stubGlobal("fetch", f);
    const seen: ProjectEpicList[] = [];
    const setError = vi.fn();
    await applyRank("p", prev, "e3", 1, (d) => void seen.push(d), setError);
    const [url, init] = f.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/api/v1/projects/p/epics/e3/rank");
    expect(init.method).toBe("PUT");
    expect(init.body).toBe('{"rank":1}');
    const [a, b, c] = order(render(seen[0]), ["e3", "e1", "e2"]);
    expect(a).toBeLessThan(b);
    expect(b).toBeLessThan(c);
    const [x, y, z] = order(render(seen[seen.length - 1]), ["e3", "e1", "e2"]);
    expect(x).toBeLessThan(y);
    expect(y).toBeLessThan(z);
    expect(setError).toHaveBeenLastCalledWith(null);
  });

  it("a 409 restores the previous order and shows the reason", async () => {
    const prev = reply(["e1", "e2", "e3"]);
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ detail: "no way" }), { status: 409 })));
    const seen: ProjectEpicList[] = [];
    const setError = vi.fn();
    await applyRank("p", prev, "e3", 1, (d) => void seen.push(d), setError);
    expect(seen[seen.length - 1]).toBe(prev);
    expect(setError).toHaveBeenLastCalledWith("no way");
    const html = render(seen[seen.length - 1], "no way");
    const [a, b, c] = order(html, ["e1", "e2", "e3"]);
    expect(a).toBeLessThan(b);
    expect(b).toBeLessThan(c);
    expect(html).toContain("no way");
  });

  it("maintenance and closed rows are not draggable nor drop targets", () => {
    const onRank = vi.fn();
    const data = list({
      epics: [
        row({ id: "o1" }),
        row({ id: "m", is_maintenance: true }),
        row({ id: "c", status: "done", state: null }),
        row({ id: "o2" }),
      ],
    });
    const { li } = tree(data, onRank);
    for (const n of [1, 2]) {
      expect(li(n).draggable).toBeUndefined();
      expect(li(n).onDrop).toBeUndefined();
      expect(li(n).onDragStart).toBeUndefined();
      expect(li(n).onDragOver).toBeUndefined();
    }
    for (const n of [0, 3]) {
      expect(li(n).draggable).toBe(true);
      expect(typeof li(n).onDrop).toBe("function");
    }
    const html = render(data);
    expect(html.match(/draggable="true"/g)).toHaveLength(2);
    // a drop on o2 after dragging o1 skips the maintenance row when ranking
    const ev = fakeEvent(new Map());
    li(0).onDragStart(ev);
    li(3).onDrop(ev);
    expect(onRank).toHaveBeenCalledWith("o1", 2);
  });

  it("Move up on the second epic sends rank 1", async () => {
    const onRank = vi.fn();
    const prev = three();
    const { lis } = tree(prev, onRank);
    const up = walk(lis[1].props.children).find((e) => e.props["aria-label"] === "Move up")!;
    (up.props.onClick as () => void)();
    expect(onRank).toHaveBeenCalledWith("e2", 1);
    const first = walk(lis[0].props.children).map((e) => e.props["aria-label"]);
    expect(first).not.toContain("Move up");
    expect(first).toContain("Move down");

    const f = vi.fn(async () => new Response(JSON.stringify(prev), { status: 200 }));
    vi.stubGlobal("fetch", f);
    await applyRank("p", prev, "e2", 1, () => {}, () => {});
    const [, init] = f.mock.calls[0] as unknown as [string, RequestInit];
    expect(init.body).toBe('{"rank":1}');
  });
});
