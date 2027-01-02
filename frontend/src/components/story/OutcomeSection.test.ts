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

describe("OutcomeSection same model", () => {
  const message = "Same model: this review ran on a/m, the model that also wrote the code.";
  const html = (ai_review: string) =>
    renderToStaticMarkup(
      createElement(OutcomeSection, { live: { ai_review } as Story, detail: null, verify: null }),
    );

  it("shows the line in amber and keeps it out of the teaser", () => {
    const out = html(`${message}\n\nLooks right.`);
    expect(out).toContain(`text-amber-400">${message}</p>`);
    expect(out.split(message)).toHaveLength(2);
    expect(out).toContain(">Looks right.</p>");
  });

  it("shows no line without the message", () => {
    expect(html("Looks right.")).not.toContain("Same model");
  });
});
