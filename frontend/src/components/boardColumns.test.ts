import { describe, expect, it } from "vitest";

import { canRunReviewAgain } from "@/components/boardColumns";

const story = {
  status: "human_review",
  base_ref: "abc",
  ai_verdict: "incomplete",
  execution: "internal",
} as const;

describe("canRunReviewAgain", () => {
  it("offers it at the code gate after an incomplete review", () => {
    expect(canRunReviewAgain(story)).toBe(true);
  });

  it.each([
    { status: "failed" },
    { base_ref: null },
    { ai_verdict: "approved" },
    { ai_verdict: "rejected" },
    { ai_verdict: null },
    { execution: "external" },
  ] as const)("hides it for %o", (change) => {
    expect(canRunReviewAgain({ ...story, ...change })).toBe(false);
  });
});
