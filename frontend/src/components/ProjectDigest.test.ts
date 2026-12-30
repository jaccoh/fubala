/** The gate decisions of the digest (node env: static markup only). */
import { renderToStaticMarkup } from "react-dom/server";
import { createElement } from "react";
import { describe, expect, it } from "vitest";

import { GateDecisions } from "@/components/ProjectDigest";
import type { DigestGateDecisions } from "@/types";

const data: DigestGateDecisions = {
  since: "2026-12-22T00:00:00Z",
  roles: { human: 1, agent: 2, auto: 3, legacy: 0, not_recorded: 4 },
  overrides: 5,
  review_skipped: 6,
  decisions: [
    {
      event_id: 1,
      story_id: "s1",
      title: "Card",
      at: "2026-12-28T00:00:00Z",
      decision: "approve",
      gate: "code",
      by: "local",
      actor_role: "agent",
      actor_label: null,
      reason: null,
      override_verify: false,
      review_skipped: false,
      text: "approved by local (agent)",
    },
  ],
};

describe("GateDecisions", () => {
  it("shows the counts and links each story", () => {
    const html = renderToStaticMarkup(createElement(GateDecisions, { data }));
    expect(html).toContain("owner 1, agent 2, automatic 3");
    expect(html).toContain("role not recorded 4");
    expect(html).toContain("verify overridden 5, review skipped 6");
    expect(html).toContain('href="/board?story=s1"');
    expect(html).toContain("approved by local (agent)");
  });
});
