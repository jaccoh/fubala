import type { Story } from "@/types";

/** The badge text of a story's merge state; null when there is nothing to say. */
export function mergedLabel(story: Story): string | null {
  switch (story.merged_state) {
    case "yes":
      return story.merged_branch && story.merged_sha
        ? `merged: ${story.merged_branch} @ ${story.merged_sha.slice(0, 8)}`
        : "merged";
    case "no":
      // without a base_ref the story never started
      return story.base_ref ? "not merged" : null;
    case "discarded":
      return `not merged, discarded: ${story.discard_reason ?? ""}`;
    case "no_code":
      return "no code";
    case "not_checked":
      return "not checked";
    default:
      return null;
  }
}

const TONE = {
  yes: "text-emerald-400",
  no: "text-amber-400",
  discarded: "text-amber-400",
  no_code: "text-zinc-500",
  not_checked: "text-zinc-500",
};

/** `truncate` keeps it to one line on a card; the full text is in `title`. */
export function MergedBadge({ story, truncate = false }: { story: Story; truncate?: boolean }) {
  const label = mergedLabel(story);
  if (!label || !story.merged_state) return null;
  const title = story.merged_state === "no_code" ? (story.no_code_reason ?? label) : label;
  return (
    <p
      className={`mt-1 text-[11px] ${truncate ? "truncate" : "break-words"} ${TONE[story.merged_state]}`}
      title={title}
    >
      {label}
    </p>
  );
}
