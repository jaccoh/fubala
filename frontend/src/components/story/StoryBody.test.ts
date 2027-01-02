import { createElement, type ReactElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { OutcomeSection } from "@/components/story/OutcomeSection";
import { StoryBody } from "@/components/story/StoryBody";
import type { Story, StoryDetail } from "@/types";

// Slot-based useState fake (see ProjectEpicsPanel.test.ts): the node env has no DOM.
const harness = vi.hoisted(() => ({ on: false, cursor: 0, slots: [] as unknown[] }));
vi.mock("react", async (orig) => {
  const real = await orig<typeof import("react")>();
  return {
    ...real,
    useState: (init: unknown) => {
      if (!harness.on) return real.useState(init);
      const i = harness.cursor++;
      if (!(i in harness.slots)) harness.slots[i] = init;
      return [harness.slots[i], (v: unknown) => void (harness.slots[i] = v)];
    },
  };
});

const live = {
  id: "r",
  title: "T",
  status: "human_review",
  kind: "code",
  depends_on: [],
  refs: [],
} as unknown as Story;

const detail = {
  ...live,
  events: [],
  notes: [],
  code_diff: null,
  evidence: { verify: { passed: false, command: "t", attempts: 1, output: "VERIFY-OUTPUT" } },
} as unknown as StoryDetail;

/** The OutcomeSection element in the tree StoryBody returns, if any. */
function findOutcome(node: unknown): ReactElement | null {
  if (Array.isArray(node)) {
    for (const n of node) {
      const found = findOutcome(n);
      if (found) return found;
    }
    return null;
  }
  if (!node || typeof node !== "object" || !("props" in node)) return null;
  const el = node as ReactElement<{ children?: unknown }>;
  return el.type === OutcomeSection ? el : findOutcome(el.props.children);
}

/** One render of the panel body; the section's state lives on while it stays mounted. */
function render(loaded: StoryDetail | null): string {
  const el = findOutcome(
    StoryBody({
      live,
      detail: loaded,
      epics: [],
      stories: [],
      projects: [],
      patchStory: () => {},
      log: "",
      activity: [],
      progress: undefined,
    }),
  );
  if (!el) {
    harness.slots = [];
    return "";
  }
  harness.cursor = 0;
  harness.on = true;
  const section = OutcomeSection(el.props as Parameters<typeof OutcomeSection>[0]);
  harness.on = false;
  return renderToStaticMarkup(createElement("div", null, section));
}

describe("StoryBody outcome while the detail loads", () => {
  beforeEach(() => {
    harness.slots = [];
  });

  it("claims no missing summary or note before the detail is there", () => {
    const html = render(null);
    expect(html).not.toContain("no summary yet");
    expect(html).not.toContain("no completion note");
  });

  it("opens the failed verify output once the detail arrives", () => {
    render(null);
    expect(render(detail)).toContain("VERIFY-OUTPUT");
  });
});
