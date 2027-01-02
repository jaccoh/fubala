import { MergedBadge } from "@/components/MergedBadge";
import type { Project, Story, StoryDetail } from "@/types";

/** Panel header: title plus the mono metadata line and the ✕ close button. */
export function StoryHeader({
  live,
  detail,
  projects,
  onClose,
}: {
  live: Story;
  /** Fetched detail, only when it refers to this very story. */
  detail?: StoryDetail | null;
  projects: Project[];
  onClose: () => void;
}) {
  const project = projects.find((p) => p.id === live.project_id);
  const decisions = detail?.decisions ?? [];
  const last = decisions.map((d) => d.decision).lastIndexOf("approve");
  const revoked =
    last >= 0 &&
    decisions.slice(last + 1).some((d) => ["reject", "discard", "retry"].includes(d.decision));
  // until the detail is loaded only the name is known, not the role
  const approved =
    live.approved_by &&
    !revoked &&
    (decisions[last]?.text ??
      `approved by ${live.approved_by}${detail ? " (role not recorded)" : ""}`);
  return (
    <header className="flex shrink-0 items-start justify-between gap-3 border-b border-zinc-800/70 px-5 py-4">
      <div className="min-w-0">
        <h2 className="truncate text-base font-semibold text-zinc-100">{live.title}</h2>
        <p className="mt-1 font-mono text-[11px] text-zinc-500">
          {live.model ?? "default"} · {live.status}
          {live.execution === "external" &&
            ` · external${live.claimed_by ? ` · claimed by ${live.claimed_by}` : ""}`}
          {live.execution === "headless" && " · headless (Claude Code CLI)"}
          {project && ` · ▣ ${project.name}`}
          {live.spec_version > 0 && ` · spec v${live.spec_version}`}
          {approved && ` · ${approved}`}
        </p>
        <MergedBadge story={live} />
      </div>
      <button
        onClick={onClose}
        className="rounded-lg p-1.5 text-zinc-500 transition hover:bg-zinc-800 hover:text-zinc-200"
      >
        ✕
      </button>
    </header>
  );
}
