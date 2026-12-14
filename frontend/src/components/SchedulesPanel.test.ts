/**
 * Schedules panel tests (node env, same pattern as TrainPanel.test.ts: no
 * jsdom — only the pure pieces, rendered to static markup).
 *
 * What is pinned here is what an operator reads per schedule: the next run
 * ("paused" when disabled), the last run with its story id and outcome, the
 * skips and failed firings with their reasons, the pull request input and the
 * gates; plus the board badge of a scheduled story.
 */
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { ScheduledBadge } from "@/components/BoardView";
import { ScheduleRow, formatWhen } from "@/components/SchedulesPanel";
import type { Schedule } from "@/types";

const STORY = "0123456789abcdef0123456789abcdef";

const schedule = (over: Partial<Schedule> = {}): Schedule => ({
  id: "s1",
  name: "renovate",
  project_id: "p1",
  cron: "7 9 * * *",
  timezone: "Europe/Amsterdam",
  title: "Review Renovate PRs",
  description: "",
  acceptance: "",
  kind: "info",
  enabled: true,
  input_block: null,
  gate_spec: "human",
  gate_code: "human",
  next_run: "2026-11-20T08:07:00+00:00",
  last_run: { fired_at: "2026-11-19T08:07:10+00:00", story_id: STORY, outcome: "human_review" },
  skip_count: 1,
  firings: [
    {
      fired_at: "2026-11-18T08:07:05+00:00",
      outcome: "skipped",
      story_id: null,
      reason: "skipped: previous run abc still open",
    },
    { fired_at: "2026-11-19T08:07:10+00:00", outcome: "filed", story_id: STORY, reason: null },
  ],
  ...over,
});

const noop = () => {};
const render = (s: Schedule): string =>
  renderToStaticMarkup(
    createElement(ScheduleRow, {
      schedule: s,
      projectName: "homelab2",
      onEdit: noop,
      onToggle: noop,
      onDelete: noop,
      onOpenStory: noop,
    }),
  );

describe("ScheduleRow", () => {
  it("shows name, project, cron with timezone and the enabled state", () => {
    const html = render(schedule());
    expect(html).toContain("renovate");
    expect(html).toContain("homelab2");
    expect(html).toContain("7 9 * * *");
    expect(html).toContain("(Europe/Amsterdam)");
    expect(html).toContain("enabled");
    expect(html).toContain("pause");
  });

  it("shows the next run and the last run with story id and outcome", () => {
    const html = render(schedule());
    expect(html).toContain(formatWhen("2026-11-20T08:07:00+00:00"));
    expect(html).toContain(formatWhen("2026-11-19T08:07:10+00:00"));
    expect(html).toContain(STORY.slice(0, 8));
    expect(html).toContain(`title="${STORY}"`);
    expect(html).toContain("human_review");
  });

  it("lists the skips with time and reason, and not the filed firings", () => {
    const html = render(schedule());
    expect(html).toContain("1 (show)");
    expect(html).toContain(formatWhen("2026-11-18T08:07:05+00:00"));
    expect(html).toContain("skipped: previous run abc still open");
    expect(html.match(/<li/g)).toHaveLength(1);
  });

  it("shows the gates, and the pull request prefix only when one is set", () => {
    const plain = render(schedule());
    expect(plain).toContain("gates: spec human, code human");
    expect(plain).not.toContain("open pull requests");
    const html = render(
      schedule({
        input_block: { kind: "open_pull_requests", head_prefix: "renovate/" },
        gate_spec: "auto",
      }),
    );
    expect(html).toContain("gates: spec auto, code human");
    expect(html).toContain("open pull requests from");
    expect(html).toContain("renovate/");
  });

  it("lists the failed firings with time and reason", () => {
    expect(render(schedule())).not.toContain("Failed");
    const html = render(
      schedule({
        firings: [
          {
            fired_at: "2026-11-20T08:07:05+00:00",
            outcome: "failed",
            story_id: null,
            reason: "failed: cannot reach https://git.example: timed out",
          },
        ],
      }),
    );
    expect(html).toContain("Failed");
    expect(html).toContain(formatWhen("2026-11-20T08:07:05+00:00"));
    expect(html).toContain("failed: cannot reach https://git.example: timed out");
  });

  it("says paused for a disabled schedule and never for one that never ran", () => {
    const html = render(
      schedule({ enabled: false, next_run: null, last_run: null, skip_count: 0, firings: [] }),
    );
    expect(html).toContain("paused");
    expect(html).toContain("disabled");
    expect(html).toContain("resume");
    expect(html).toContain("never");
    expect(html).not.toContain("<details");
  });
});

describe("ScheduledBadge", () => {
  it("marks a story filed by a schedule and nothing else", () => {
    const badge = (schedule_id: string | null | undefined) =>
      renderToStaticMarkup(createElement(ScheduledBadge, { story: { schedule_id } }));
    expect(badge("s1")).toContain(">scheduled<");
    expect(badge(null)).toBe("");
    expect(badge(undefined)).toBe("");
  });
});
