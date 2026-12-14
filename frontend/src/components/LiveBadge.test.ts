import { describe, expect, it } from "vitest";

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { LiveBadge, RepoLiveRows, effectiveLiveState } from "@/components/LiveBadge";
import type { Project, ProjectLive, Story } from "@/types";

const story = (live_state: Story["live_state"]) => ({ live_state }) as Story;
const projectWith = (status: string): Project =>
  ({
    live: {
      checked_at: null,
      repos: [{ repo: "app", primary: true, status, reason: null }],
    },
  }) as unknown as Project;

describe("LiveBadge", () => {
  it("renders the three states", () => {
    expect(renderToStaticMarkup(createElement(LiveBadge, { state: "live" }))).toContain(">live<");
    expect(renderToStaticMarkup(createElement(LiveBadge, { state: "not_live" }))).toContain("not live");
    expect(renderToStaticMarkup(createElement(LiveBadge, { state: "unknown" }))).toContain("live unknown");
  });

  it("downgrades not_live when the primary repo is not ok", () => {
    expect(effectiveLiveState(story("not_live"), projectWith("ok"))).toBe("not_live");
    expect(effectiveLiveState(story("not_live"), projectWith("unknown"))).toBe("unknown");
    expect(effectiveLiveState(story("not_live"), undefined)).toBe("unknown");
    expect(effectiveLiveState(story("live"), undefined)).toBe("live");
  });

  it("renders repo rows in ok and unknown forms", () => {
    const live: ProjectLive = {
      checked_at: null,
      repos: [
        {
          repo: "app",
          primary: true,
          status: "ok",
          reason: null,
          running_image: "r/app:T1",
          running_tag: "T1",
          newest_build: { tag: "T2", commit_sha: "a", built_at: "2026-01-01T00:00:00Z" },
        },
        {
          repo: "lib",
          primary: false,
          status: "unknown",
          reason: "live state not checked yet",
          running_image: null,
          running_tag: null,
          newest_build: null,
        },
      ],
    };
    const html = renderToStaticMarkup(createElement(RepoLiveRows, { live }));
    expect(html).toContain("newest T2");
    expect(html).toContain("running T1");
    expect(html).toContain("unknown: live state not checked yet");
  });
});
