/**
 * ProjectReview panel tests (node env, same pattern as BoardView.test.ts:
 * no jsdom, no rendering — only the pure helpers the panel renders with).
 *
 * What is pinned here is the wording of the review cadence line, the
 * postponed note of a cycle and its short sha range. Timestamps are derived
 * from the Date so the assertions hold in any test TZ or locale.
 */
import { describe, expect, it } from "vitest";

import { postponed, range, summary } from "@/components/ProjectReview";
import type { ProjectReviewStatus, ReviewCycle } from "@/types";

const SHA_A = "0123456789abcdef0123456789abcdef01234567";
const SHA_B = "fedcba9876543210fedcba9876543210fedcba98";
const AT = "2026-10-26T11:29:59Z";

const local = (iso: string): string => new Date(iso).toLocaleString();

const cycle = (over: Partial<ReviewCycle> = {}): ReviewCycle => ({
  id: "c1",
  from_sha: SHA_A,
  to_sha: SHA_B,
  review_story_id: null,
  status: "done",
  postponed_at: null,
  postponed_by: null,
  postpone_reason: null,
  opened_at: "2026-10-25T09:00:00Z",
  completed_at: AT,
  ...over,
});

const status = (over: Partial<ProjectReviewStatus> = {}): ProjectReviewStatus => ({
  review_every: 20,
  status: "ok",
  last_cycle: cycle(),
  commits_since: 7,
  baseline_sha: SHA_B,
  note: null,
  next_trigger_in: 13,
  open_cycle: null,
  ...over,
});

describe("summary", () => {
  it("says the cadence is off", () => {
    expect(summary(status({ status: "off" }))).toBe("review cadence off");
  });

  it("adds the note when the commit count is unavailable", () => {
    expect(summary(status({ status: "unavailable", note: "no git checkout" }))).toBe(
      "commit count unavailable (no git checkout)",
    );
  });

  it("drops the parentheses when unavailable without a note", () => {
    expect(summary(status({ status: "unavailable", note: null }))).toBe(
      "commit count unavailable",
    );
  });

  it("states the local time of the last completed review", () => {
    expect(summary(status())).toBe(
      `last review ${local(AT)}, 7 commits since, next trigger in 13 commits (every 20)`,
    );
  });

  it("says never without a last cycle", () => {
    expect(summary(status({ last_cycle: null }))).toBe(
      "last review never, 7 commits since, next trigger in 13 commits (every 20)",
    );
  });

  it("says never when the last cycle has no completed_at", () => {
    expect(summary(status({ last_cycle: cycle({ completed_at: null }) }))).toBe(
      "last review never, 7 commits since, next trigger in 13 commits (every 20)",
    );
  });

  it("leaves out commits_since when it is null", () => {
    expect(summary(status({ last_cycle: null, commits_since: null }))).toBe(
      "last review never, next trigger in 13 commits (every 20)",
    );
  });

  it("leaves out next_trigger_in when it is null", () => {
    expect(summary(status({ last_cycle: null, next_trigger_in: null }))).toBe(
      "last review never, 7 commits since (every 20)",
    );
  });

  it("leaves out both counts when both are null", () => {
    expect(
      summary(status({ last_cycle: null, commits_since: null, next_trigger_in: null })),
    ).toBe("last review never (every 20)");
  });

  it("still renders counts of zero", () => {
    expect(summary(status({ last_cycle: null, commits_since: 0, next_trigger_in: 0 }))).toBe(
      "last review never, 0 commits since, next trigger in 0 commits (every 20)",
    );
  });
});

describe("postponed", () => {
  it.each<[string | null, string | null, string | null, string]>([
    [null, null, null, ""],
    ["owner", null, null, "postponed by owner"],
    [null, AT, null, `postponed at ${local(AT)}`],
    [null, null, "release week", "postponed: release week"],
    ["owner", AT, null, `postponed by owner at ${local(AT)}`],
    ["owner", null, "release week", "postponed by owner: release week"],
    [null, AT, "release week", `postponed at ${local(AT)}: release week`],
    ["owner", AT, "release week", `postponed by owner at ${local(AT)}: release week`],
  ])("by=%s at=%s reason=%s", (by, at, reason, expected) => {
    expect(
      postponed(cycle({ postponed_by: by, postponed_at: at, postpone_reason: reason })),
    ).toBe(expected);
  });
});

describe("range", () => {
  it("truncates 40-char shas to 8", () => {
    expect(range(cycle())).toBe("01234567..fedcba98");
  });

  it("passes shas shorter than 8 through unchanged", () => {
    expect(range(cycle({ from_sha: "abc123", to_sha: "def" }))).toBe("abc123..def");
  });
});
