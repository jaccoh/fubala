/** Merged or discarded on the card, the story header and the board filter
 * (node env: static markup only, as BoardView.test.ts). */
import { renderToStaticMarkup } from "react-dom/server";
import { createElement } from "react";
import { describe, expect, it } from "vitest";

import { BoardView, StoryCard, matchesMergedFilter } from "@/components/BoardView";
import { MergedBadge, mergedLabel } from "@/components/MergedBadge";
import { StoryHeader } from "@/components/story/StoryHeader";
import { useStore } from "@/store";
import { MERGED_FILTERS } from "@/types";
import type { MergedState, Story } from "@/types";

const story = (over: Partial<Story> = {}): Story =>
  ({
    id: "s1",
    title: "Card",
    status: "done",
    depends_on: [],
    epic_id: null,
    project_id: null,
    base_ref: "abc",
    spec_version: 0,
    updated_at: "2026-12-01T00:00:00Z",
    ...over,
  }) as Story;

const merged = story({
  merged_state: "yes",
  merged_branch: "main",
  merged_sha: "0123456789abcdef",
});

const badge = (s: Story) => renderToStaticMarkup(createElement(MergedBadge, { story: s }));

describe("MergedBadge", () => {
  it("has a text for each state", () => {
    expect(mergedLabel(merged)).toBe("merged: main @ 01234567");
    expect(mergedLabel(story({ merged_state: "no" }))).toBe("not merged");
    expect(mergedLabel(story({ merged_state: "discarded", discard_reason: "old idea" }))).toBe(
      "not merged, discarded: old idea",
    );
    expect(mergedLabel(story({ merged_state: "no_code" }))).toBe("no code");
    expect(mergedLabel(story({ merged_state: "not_checked" }))).toBe("not checked");
  });

  it("renders nothing without a state or for a story that never started", () => {
    expect(badge(story({ merged_state: null }))).toBe("");
    expect(badge(story())).toBe("");
    expect(badge(story({ merged_state: "no", base_ref: null }))).toBe("");
  });

  it("keeps the no-code reason in the title", () => {
    const html = badge(story({ merged_state: "no_code", no_code_reason: "already there" }));
    expect(html).toContain('title="already there"');
    expect(html).toContain(">no code<");
  });

  it("is one truncated line on the card and full text in the header", () => {
    const card = renderToStaticMarkup(
      createElement(StoryCard, { story: merged, blockedBy: [], projectFilter: null }),
    );
    expect(card).toMatch(/truncate[^"]*" title="merged: main @ 01234567"/);
    const header = renderToStaticMarkup(
      createElement(StoryHeader, { live: merged, projects: [], onClose: () => {} }),
    );
    expect(header).toMatch(/break-words[^"]*" title="merged: main @ 01234567"/);
  });
});

describe("board merge filter", () => {
  const states: (MergedState | null)[] = [
    "yes",
    "no",
    "discarded",
    "no_code",
    "not_checked",
    null,
  ];
  const kept = (filter: (typeof MERGED_FILTERS)[number] | null) =>
    states.filter((s) => matchesMergedFilter({ merged_state: s }, filter));

  it("matches each exact state and unmerged", () => {
    expect(kept(null)).toEqual(states);
    expect(kept("unmerged")).toEqual(["no", "discarded", "not_checked"]);
    for (const filter of MERGED_FILTERS) {
      if (filter !== "unmerged") expect(kept(filter)).toEqual([filter]);
    }
  });

  it("filters the cards of the board", () => {
    // static markup reads the store's initial state
    Object.assign(useStore.getInitialState(), {
      stories: [
        story({ id: "a", title: "Landed one", merged_state: "yes" }),
        story({ id: "b", title: "Unproven one", merged_state: "not_checked" }),
      ],
      mergedFilter: "unmerged",
    });
    const html = renderToStaticMarkup(createElement(BoardView));
    expect(html).toContain("Unproven one");
    expect(html).not.toContain("Landed one");
    expect(html).toContain("not merged or not checked");
  });
});
