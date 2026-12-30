import { useState } from "react";

import { api } from "@/api";
import { useStore } from "@/store";
import type { Project, Story } from "@/types";

/** The actor the board sends as `by`: the project's coordinator, else "local"
 *  (the guard accepts any non-blank `by` when no coordinator is set). */
export function triageBy(project: Pick<Project, "coordinator"> | undefined): string {
  return project?.coordinator?.trim() || "local";
}

export function canSubmitDecline(reason: string): boolean {
  return reason.trim() !== "";
}

export interface AcceptForm {
  title: string;
  description: string;
  acceptance: string;
}

/** The list row holds no long texts: Accept fetches the story it edits. */
export async function loadAccept(id: string): Promise<{ story: Story; form: AcceptForm }> {
  const story = await api.getStory(id);
  const { title, description = "", acceptance = "" } = story;
  return { story, form: { title, description, acceptance } };
}

/** Only the non-blank fields that differ from the story; blanks never erase. */
export function acceptEdits(
  story: Pick<Story, "title" | "description" | "acceptance">,
  form: AcceptForm,
): Partial<AcceptForm> {
  const edits: Partial<AcceptForm> = {};
  for (const k of ["title", "description", "acceptance"] as const) {
    if (form[k].trim() !== "" && form[k] !== story[k]) edits[k] = form[k];
  }
  return edits;
}

const INPUT =
  "w-full rounded-lg border border-zinc-700 bg-zinc-900 px-2 py-1.5 text-xs text-zinc-200 outline-none focus:border-zinc-500";
const SUBMIT =
  "rounded-lg bg-sky-600 px-3 py-1.5 text-xs font-medium text-white transition hover:bg-sky-500 disabled:cursor-not-allowed disabled:opacity-40";
const GHOST =
  "rounded-lg border border-zinc-700 px-3 py-1.5 text-xs text-zinc-300 transition hover:bg-zinc-800";

export function DeclineForm({
  reason,
  onReason,
  onSubmit,
  onCancel,
  busy,
}: {
  reason: string;
  onReason: (v: string) => void;
  onSubmit: () => void;
  onCancel: () => void;
  busy?: boolean;
}) {
  return (
    <div className="space-y-2">
      <textarea
        value={reason}
        onChange={(e) => onReason(e.target.value)}
        placeholder="Reason (required)"
        rows={2}
        className={INPUT}
      />
      <div className="flex gap-2">
        <button
          type="button"
          onClick={onSubmit}
          disabled={busy || !canSubmitDecline(reason)}
          className={SUBMIT}
        >
          Decline
        </button>
        <button type="button" onClick={onCancel} className={GHOST}>
          Cancel
        </button>
      </div>
    </div>
  );
}

export function AcceptFields({
  form,
  onForm,
  onSubmit,
  onCancel,
  busy,
}: {
  form: AcceptForm;
  onForm: (v: AcceptForm) => void;
  onSubmit: () => void;
  onCancel: () => void;
  busy?: boolean;
}) {
  return (
    <div className="space-y-2">
      <input
        value={form.title}
        onChange={(e) => onForm({ ...form, title: e.target.value })}
        placeholder="Title"
        className={INPUT}
      />
      <textarea
        value={form.description}
        onChange={(e) => onForm({ ...form, description: e.target.value })}
        placeholder="Description"
        rows={3}
        className={INPUT}
      />
      <textarea
        value={form.acceptance}
        onChange={(e) => onForm({ ...form, acceptance: e.target.value })}
        placeholder="Acceptance criteria"
        rows={2}
        className={INPUT}
      />
      <div className="flex gap-2">
        <button type="button" disabled={busy} onClick={onSubmit} className={SUBMIT}>
          Accept
        </button>
        <button type="button" onClick={onCancel} className={GHOST}>
          Cancel
        </button>
      </div>
    </div>
  );
}

type Mode = "accept" | "decline" | "merge" | null;

/** Accept / Decline / Merge into controls for one unrefined Intake card.
 *  Rendered beside the card button, never inside it. */
export function IntakeTriage({
  story,
  project,
}: {
  story: Story;
  project: Project | undefined;
}) {
  const acceptStory = useStore((s) => s.acceptStory);
  const declineStory = useStore((s) => s.declineStory);
  const mergeIntoStory = useStore((s) => s.mergeIntoStory);
  const [mode, setMode] = useState<Mode>(null);
  const [fetched, setFetched] = useState<Story | null>(null);
  const [form, setForm] = useState<AcceptForm>({ title: "", description: "", acceptance: "" });
  const [reason, setReason] = useState("");
  const [target, setTarget] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const by = triageBy(project);

  const run = async (action: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await action();
      setMode(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };
  const open = (m: Mode) => {
    setError(null);
    setMode(m);
  };
  const openAccept = async () => {
    setBusy(true);
    setError(null);
    try {
      const loaded = await loadAccept(story.id);
      setFetched(loaded.story);
      setForm(loaded.form);
      setMode("accept");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mt-1.5 space-y-2 text-xs">
      {mode === null && (
        <div className="flex flex-wrap gap-2">
          <button type="button" disabled={busy} onClick={openAccept} className={GHOST}>
            Accept
          </button>
          <button type="button" disabled={busy} onClick={() => open("decline")} className={GHOST}>
            Decline
          </button>
          <button type="button" disabled={busy} onClick={() => open("merge")} className={GHOST}>
            Merge into
          </button>
        </div>
      )}
      {mode === "accept" && fetched && (
        <AcceptFields
          form={form}
          onForm={setForm}
          busy={busy}
          onSubmit={() => run(() => acceptStory(story.id, by, acceptEdits(fetched, form)))}
          onCancel={() => open(null)}
        />
      )}
      {mode === "decline" && (
        <DeclineForm
          reason={reason}
          onReason={setReason}
          busy={busy}
          onSubmit={() => run(() => declineStory(story.id, by, reason.trim()))}
          onCancel={() => open(null)}
        />
      )}
      {mode === "merge" && (
        <div className="space-y-2">
          <input
            value={target}
            onChange={(e) => setTarget(e.target.value)}
            placeholder="Target story id"
            className={`${INPUT} font-mono`}
          />
          <div className="flex gap-2">
            <button
              type="button"
              disabled={busy || target.trim() === ""}
              onClick={() => run(() => mergeIntoStory(story.id, by, target.trim()))}
              className={SUBMIT}
            >
              Merge into
            </button>
            <button type="button" onClick={() => open(null)} className={GHOST}>
              Cancel
            </button>
          </div>
        </div>
      )}
      {error && <p className="text-[11px] text-red-400">{error}</p>}
    </div>
  );
}
