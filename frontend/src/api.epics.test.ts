/** Epic API client and store actions with a stubbed fetch (node env). */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "@/api";
import { useStore } from "@/store";

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  fetchMock = vi.fn(async () => new Response(JSON.stringify({}), { status: 200 }));
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => vi.unstubAllGlobals());

const lastCall = () => {
  const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
  return { url, method: init.method, body: init.body ? JSON.parse(init.body as string) : null };
};

describe("epic api", () => {
  it("createEpic and patchEpic send target_branch", async () => {
    await api.createEpic({ title: "t", target_branch: "proto/a" });
    expect(lastCall().body).toMatchObject({ target_branch: "proto/a" });
    fetchMock.mockClear();
    await api.patchEpic("e1", { target_branch: "proto/b" });
    expect(lastCall()).toMatchObject({ method: "PATCH", body: { target_branch: "proto/b" } });
  });

  it("store createEpic leaves target_branch out when empty", async () => {
    useStore.setState({ refreshEpics: async () => {} });
    await useStore.getState().createEpic("t", undefined, "  ");
    expect(lastCall().body).not.toHaveProperty("target_branch");
    fetchMock.mockClear();
    await useStore.getState().createEpic("t", undefined, " proto/a ");
    expect(lastCall().body).toMatchObject({ target_branch: "proto/a" });
  });

  it("store patchEpicVerifyCommand sends a trimmed verify_command, empty clears", async () => {
    useStore.setState({ refreshEpics: async () => {} });
    await useStore.getState().patchEpicVerifyCommand("e1", "  make test-fast ");
    expect(lastCall()).toMatchObject({ method: "PATCH", body: { verify_command: "make test-fast" } });
    fetchMock.mockClear();
    await useStore.getState().patchEpicVerifyCommand("e1", " ");
    expect(lastCall().body).toEqual({ verify_command: "" });
  });

  it("sync, promote and abandon POST to their routes", async () => {
    await api.syncEpicMain("e1");
    expect(lastCall()).toMatchObject({ url: "/api/v1/epics/e1/sync-main", method: "POST" });
    fetchMock.mockClear();
    await api.promoteEpic("e1", "local", "p");
    expect(lastCall()).toMatchObject({
      url: "/api/v1/epics/e1/promote",
      method: "POST",
      body: { by: "local", project: "p" },
    });
    fetchMock.mockClear();
    await api.abandonEpic("e1");
    expect(lastCall()).toMatchObject({ url: "/api/v1/epics/e1/abandon", method: "POST" });
  });
});
