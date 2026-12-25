import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";

import { Sidebar } from "@/components/Sidebar";
import { useStore } from "@/store";

// keep Web Audio out of the node test env
// renderToStaticMarkup skips effects; run them inline so the whoami call fires
vi.mock("react", async (orig) => ({
  ...(await orig<typeof import("react")>()),
  useEffect: (fn: () => void) => {
    fn();
  },
}));

vi.mock("@/utils/softDing", () => ({ playReviewDing: vi.fn() }));

describe("Sidebar", () => {
  it("renders the logo image with the accessible name Fubala", () => {
    const html = renderToStaticMarkup(createElement(Sidebar, { onSignIn: () => {} }));
    expect(html).toMatch(/<img[^>]*alt="Fubala"/);
  });
});

describe("Sidebar whoami", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    useStore.setState({ authRequired: false });
  });

  it("sets authRequired when whoami answers 401", async () => {
    const calls: string[] = [];
    vi.stubGlobal("fetch", async (input: string | URL | Request) => {
      calls.push(String(input));
      return {
        ok: false,
        status: 401,
        statusText: "Unauthorized",
        json: async () => ({ detail: "authentication required" }),
        text: async () => "",
      } as unknown as Response;
    });
    renderToStaticMarkup(createElement(Sidebar, { onSignIn: () => {} }));
    await vi.waitFor(() => expect(useStore.getState().authRequired).toBe(true));
    expect(calls.some((u) => u.endsWith("/auth/whoami"))).toBe(true);
  });
});
