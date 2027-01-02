/** An action's detail refresh must never put one story's detail in another's panel. */
import { beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "@/api";
import { useStore } from "@/store";
import type { StoryDetail } from "@/types";

vi.mock("@/utils/softDing", () => ({ playReviewDing: vi.fn() }));
vi.mock("@/api", () => {
  const action = (id: string) =>
    Promise.resolve({ id, updated_at: "2026-01-01T00:00:00+00:00" });
  return {
    isUnauthorized: () => false,
    api: {
      getStory: vi.fn(),
      storyAction: action,
      supersedeStory: action,
      acceptStory: action,
      declineStory: action,
      mergeIntoStory: action,
      retryLanding: action,
      retryFresh: action,
      retryReview: action,
    },
  };
});

const detailOf = (id: string, title = id) => ({ id, title, events: [] }) as unknown as StoryDetail;

/** `getStory` calls, each resolved by hand. */
let pending: { id: string; resolve: (d: StoryDetail) => void }[] = [];
const settle = () => new Promise((r) => setTimeout(r, 0));

beforeEach(() => {
  pending = [];
  vi.mocked(api.getStory).mockImplementation(
    (id) => new Promise((resolve) => void pending.push({ id, resolve })),
  );
  useStore.setState({ stories: [], openStoryId: "a", storyDetail: detailOf("a", "old") });
});

const store = () => useStore.getState();
const actions: [string, () => Promise<void>][] = [
  ["storyAction", () => store().storyAction("a", "queue")],
  ["supersedeStory", () => store().supersedeStory("a", "t", "b", "r")],
  ["acceptStory", () => store().acceptStory("a", "t")],
  ["declineStory", () => store().declineStory("a", "t", "r")],
  ["mergeIntoStory", () => store().mergeIntoStory("a", "t", "b")],
  ["retryLanding", () => store().retryLanding("a", "t")],
  ["retryFresh", () => store().retryFresh("a", "t", "r")],
  ["retryReview", () => store().retryReview("a", "t", "r")],
];

describe.each(actions)("%s detail refresh", (_name, act) => {
  it("keeps B shown when A's detail arrives last", async () => {
    const acting = act();
    await settle();
    const opening = store().openStory("b");
    expect(pending.map((p) => p.id)).toEqual(["a", "b"]);
    pending[1].resolve(detailOf("b"));
    await opening;
    pending[0].resolve(detailOf("a"));
    await acting;
    expect(store().openStoryId).toBe("b");
    expect(store().storyDetail?.id).toBe("b");
  });

  it("shows A's new detail while A stays open", async () => {
    const acting = act();
    await settle();
    pending[0].resolve(detailOf("a", "new"));
    await acting;
    expect(store().storyDetail).toEqual(detailOf("a", "new"));
  });
});
