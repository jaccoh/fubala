import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { InitErrorBanner } from "@/components/InitErrorBanner";

describe("InitErrorBanner", () => {
  it("shows each failed part and its message", () => {
    const html = renderToStaticMarkup(
      createElement(InitErrorBanner, {
        errors: [{ part: "providers/limits", message: "500 Internal Server Error" }],
      }),
    );
    expect(html).toContain("providers/limits");
    expect(html).toContain("500 Internal Server Error");
  });

  it("renders nothing for an empty list", () => {
    expect(renderToStaticMarkup(createElement(InitErrorBanner, { errors: [] }))).toBe("");
  });
});
