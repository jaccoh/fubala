import { useCallback, useEffect, useState } from "react";

import { api } from "@/api";
import type { Project, ProjectReviewStatus, ReviewCycle } from "@/types";

const BUTTON =
  "rounded-lg border border-zinc-700 px-2 py-1 text-[11px] text-zinc-300 transition hover:bg-zinc-800 disabled:opacity-30";
const LABEL = "text-[10px] font-semibold tracking-wide text-zinc-500 uppercase";

const time = (iso: string | null) => (iso ? new Date(iso).toLocaleString() : "");
export const range = (c: ReviewCycle) => `${c.from_sha.slice(0, 8)}..${c.to_sha.slice(0, 8)}`;

export const postponed = (c: ReviewCycle) =>
  c.postponed_at || c.postponed_by || c.postpone_reason
    ? `postponed${c.postponed_by ? ` by ${c.postponed_by}` : ""}${
        c.postponed_at ? ` at ${time(c.postponed_at)}` : ""
      }${c.postpone_reason ? `: ${c.postpone_reason}` : ""}`
    : "";

export const summary = (s: ProjectReviewStatus) => {
  if (s.status === "off") return "review cadence off";
  if (s.status === "unavailable") {
    return `commit count unavailable${s.note ? ` (${s.note})` : ""}`;
  }
  const parts = [`last review ${time(s.last_cycle?.completed_at ?? null) || "never"}`];
  if (s.commits_since != null) parts.push(`${s.commits_since} commits since`);
  if (s.next_trigger_in != null) parts.push(`next trigger in ${s.next_trigger_in} commits`);
  return `${parts.join(", ")} (every ${s.review_every})`;
};

/** A project's review cadence: the last completed review, commits landed
 *  since, the next trigger, the open cycle and the cycle history. Display
 *  only; postponing a cycle is human-only and not offered here. */
export function ProjectReview({ project }: { project: Project }) {
  const [open, setOpen] = useState(false);
  const [status, setStatus] = useState<ProjectReviewStatus | null>(null);
  const [cycles, setCycles] = useState<ReviewCycle[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setBusy(true);
    try {
      const [s, c] = await Promise.all([
        api.getProjectReviewStatus(project.id),
        api.listProjectReviewCycles(project.id),
      ]);
      setStatus(s);
      setCycles(c);
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }, [project.id]);

  useEffect(() => {
    void load();
  }, [load]);

  const openCycle = status?.open_cycle ?? null;

  return (
    <div className="mt-2 rounded-lg border border-zinc-800/60 bg-zinc-950/40 p-2.5">
      <div className="flex flex-wrap items-center gap-2">
        <button onClick={() => setOpen(!open)} className={LABEL}>
          {open ? "▾" : "▸"} review
        </button>
        {status && <span className="text-[10px] text-zinc-500">{summary(status)}</span>}
        <button onClick={() => void load()} disabled={busy} className={BUTTON}>
          reload
        </button>
      </div>
      {error && <p className="mt-1 text-[11px] text-red-400">{error}</p>}
      {openCycle && (
        <p className="mt-1 text-[11px] text-zinc-300">
          open cycle {range(openCycle)}, opened {time(openCycle.opened_at)}
          {postponed(openCycle) && (
            <span className="text-amber-400">, {postponed(openCycle)}</span>
          )}
        </p>
      )}
      {open && status && (
        <div className="mt-2 text-[11px] text-zinc-300">
          <p className={LABEL}>Cycles</p>
          {cycles.length === 0 && <p className="text-zinc-500">none</p>}
          {cycles.map((c) => (
            <p key={c.id}>
              {c.status} {range(c)}{" "}
              <span className="text-zinc-500">
                opened {time(c.opened_at)}
                {c.completed_at ? `, completed ${time(c.completed_at)}` : ""}
                {c.review_story_id ? `, story ${c.review_story_id.slice(0, 8)}` : ""}
                {postponed(c) ? `, ${postponed(c)}` : ""}
              </span>
            </p>
          ))}
        </div>
      )}
    </div>
  );
}
