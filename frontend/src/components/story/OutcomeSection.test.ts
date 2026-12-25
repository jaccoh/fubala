import { describe, expect, it } from "vitest";

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { OutcomeSection } from "@/components/story/OutcomeSection";
import type { EvidenceVerify, Story } from "@/types";

const render = (over: Partial<EvidenceVerify>) =>
  renderToStaticMarkup(
    createElement(OutcomeSection, {
      live: {} as Story,
      detail: null,
      verify: { passed: false, command: "pytest", output: "tail", ...over },
    }),
  );

describe("OutcomeSection failed tests", () => {
  it("lists the ids and the omitted count above the output", () => {
    const html = render({ failed_tests: ["a.py::test_one"], failed_tests_omitted: 10 });
    expect(html.indexOf("a.py::test_one")).toBeGreaterThan(-1);
    expect(html.indexOf("and 10 more")).toBeLessThan(html.indexOf("<pre"));
  });

  it("renders without the fields", () => {
    const html = render({});
    expect(html).toContain("tail");
    expect(html).not.toContain(" more");
  });
});

describe("OutcomeSection reused verify", () => {
  it("shows the badge with the local time", () => {
    const ran_at = "2026-12-22T14:45:00Z";
    const html = render({ passed: true, reused: true, ran_at });
    expect(html).toContain(`reused · ${new Date(ran_at).toLocaleString()}`);
  });

  it("shows nothing without the fields", () => {
    expect(render({ passed: true })).not.toContain("reused");
  });
});
