import type { Project, ProjectLive, Story } from "@/types";

type LiveState = "live" | "shadow" | "off" | "not_live" | "unknown";

const LABEL: Record<LiveState, string> = {
  live: "live",
  shadow: "shadow",
  off: "switched off",
  not_live: "not live",
  unknown: "live unknown",
};

const TONE: Record<LiveState, string> = {
  live: "bg-emerald-950/80 text-emerald-300",
  shadow: "bg-violet-950/80 text-violet-300",
  off: "bg-violet-950/80 text-violet-300",
  not_live: "bg-amber-950/80 text-amber-300",
  unknown: "bg-zinc-800 text-zinc-400",
};

/** Never not_live while the primary repo's live state is unknown. */
export function effectiveLiveState(story: Story, project: Project | undefined): LiveState | null {
  const state = story.live_state ?? null;
  if (state !== "not_live") return state;
  const primary = project?.live?.repos.find((r) => r.primary);
  return primary && primary.status === "ok" ? "not_live" : "unknown";
}

export function LiveBadge({ state }: { state: LiveState }) {
  return (
    <span className={`shrink-0 rounded px-1 text-[10px] ${TONE[state]}`}>{LABEL[state]}</span>
  );
}

export function RepoLiveRows({ live }: { live: ProjectLive }) {
  return (
    <div className="mb-3 space-y-0.5 text-xs text-zinc-400">
      {live.repos.map((r) => (
        <p key={r.repo} className="flex flex-wrap gap-x-2">
          <span className="font-mono text-zinc-300">{r.repo}</span>
          {r.status === "ok" ? (
            <>
              <span>newest {r.newest_build?.tag ?? "unknown"}</span>
              <span>running {r.running_tag ?? "unknown"}</span>
            </>
          ) : (
            <span>unknown: {r.reason ?? "no reason given"}</span>
          )}
        </p>
      ))}
    </div>
  );
}
