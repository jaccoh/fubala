/** The header's approval text (node env: static markup only). */
import { renderToStaticMarkup } from "react-dom/server";
import { createElement } from "react";
import { describe, expect, it } from "vitest";

import { StoryHeader } from "@/components/story/StoryHeader";
import type { Story, StoryDetail } from "@/types";

const live = {
  id: "s1",
  title: "Card",
  status: "done",
  depends_on: [],
  spec_version: 0,
  approved_by: "local",
} as unknown as Story;

const render = (detail: StoryDetail | null) =>
  renderToStaticMarkup(
    createElement(StoryHeader, { live, detail, projects: [], onClose: () => {} }),
  );

describe("StoryHeader approval", () => {
  it("shows the newest approval's text once the detail is loaded", () => {
    const detail = {
      ...live,
      decisions: [
        { decision: "approve", text: "approved by local (agent)" },
        { decision: "approve", text: "approved by alex (owner)" },
        { decision: "reject", text: "rejected by local (agent)" },
      ],
    } as unknown as StoryDetail;
    expect(render(detail)).toContain("approved by alex (owner)");
    expect(render(detail)).not.toContain("(agent)");
    expect(render(null)).toContain("approved by local");
  });
});
