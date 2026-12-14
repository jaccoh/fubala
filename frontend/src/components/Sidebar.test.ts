import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import { Sidebar } from "@/components/Sidebar";

// keep Web Audio out of the node test env
vi.mock("@/utils/softDing", () => ({ playReviewDing: vi.fn() }));

describe("Sidebar", () => {
  it("renders the logo image with the accessible name Fubala", () => {
    const html = renderToStaticMarkup(createElement(Sidebar, { onSignIn: () => {} }));
    expect(html).toMatch(/<img[^>]*alt="Fubala"/);
  });
});
