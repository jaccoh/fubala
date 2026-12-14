import { useEffect, useState } from "react";

import { api } from "@/api";
import { useStore } from "@/store";
import type { Project, Schedule, ScheduleInput, StoryGate, StoryKind } from "@/types";

const INPUT =
  "w-full rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-zinc-500";
const LABEL = "text-[11px] font-semibold tracking-wide text-zinc-500 uppercase";

/** Local date and time of an ISO instant. */
export const formatWhen = (iso: string): string => new Date(iso).toLocaleString();

/** One schedule: what fires when, the next and last run, its skips and failures. */
export function ScheduleRow({
  schedule,
  projectName,
  onEdit,
  onToggle,
  onDelete,
  onOpenStory,
}: {
  schedule: Schedule;
  projectName: string;
  onEdit: () => void;
  onToggle: () => void;
  onDelete: () => void;
  onOpenStory: (storyId: string) => void;
}) {
  const last = schedule.last_run;
  const skips = schedule.firings.filter((f) => f.outcome === "skipped");
  const failures = schedule.firings.filter((f) => f.outcome === "failed");
  return (
    <div className="rounded-xl border border-zinc-800/80 bg-zinc-900/60 p-4">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <p className="text-sm font-medium text-zinc-200">
            {schedule.name}
            <span
              className={`ml-2 rounded px-1 text-[10px] font-semibold ${
                schedule.enabled
                  ? "bg-emerald-950/80 text-emerald-300"
                  : "bg-zinc-800 text-zinc-400"
              }`}
            >
              {schedule.enabled ? "enabled" : "disabled"}
            </span>
          </p>
          <p className="mt-1 text-[11px] text-zinc-500">
            {projectName} · <span className="font-mono">{schedule.cron}</span> ({schedule.timezone})
            · {schedule.kind} · gates: spec {schedule.gate_spec}, code {schedule.gate_code}
          </p>
          {schedule.input_block && (
            <p className="mt-1 text-[11px] text-zinc-500">
              Input: open pull requests from{" "}
              <span className="font-mono">{schedule.input_block.head_prefix}</span>
            </p>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-2 text-[11px]">
          <button onClick={onToggle} className="text-zinc-400 transition hover:text-zinc-100">
            {schedule.enabled ? "pause" : "resume"}
          </button>
          <button onClick={onEdit} className="text-zinc-400 transition hover:text-zinc-100">
            edit
          </button>
          <button onClick={onDelete} className="text-zinc-600 transition hover:text-red-400">
            delete
          </button>
        </div>
      </div>
      <dl className="mt-3 grid grid-cols-[5rem_1fr] gap-y-1 text-[11px] text-zinc-400">
        <dt className="text-zinc-600">Next run</dt>
        <dd>{schedule.next_run ? formatWhen(schedule.next_run) : "paused"}</dd>
        <dt className="text-zinc-600">Last run</dt>
        <dd>
          {last ? (
            <>
              {formatWhen(last.fired_at)} ·{" "}
              <button
                onClick={() => onOpenStory(last.story_id)}
                className="font-mono text-sky-300/90 hover:underline"
                title={last.story_id}
              >
                {last.story_id.slice(0, 8)}
              </button>{" "}
              · {last.outcome}
            </>
          ) : (
            "never"
          )}
        </dd>
        <dt className="text-zinc-600">Skips</dt>
        <dd>
          {skips.length === 0 ? (
            schedule.skip_count
          ) : (
            <details>
              <summary className="cursor-pointer">{schedule.skip_count} (show)</summary>
              <ul className="mt-1 space-y-0.5">
                {skips.map((f) => (
                  <li key={f.fired_at}>
                    {formatWhen(f.fired_at)} · {f.reason}
                  </li>
                ))}
              </ul>
            </details>
          )}
        </dd>
        {failures.length > 0 && (
          <>
            <dt className="text-red-400/80">Failed</dt>
            <dd>
              <ul className="space-y-0.5">
                {failures.map((f) => (
                  <li key={f.fired_at}>
                    {formatWhen(f.fired_at)} · {f.reason}
                  </li>
                ))}
              </ul>
            </dd>
          </>
        )}
      </dl>
    </div>
  );
}

const blank = (projectId: string): ScheduleInput => ({
  name: "",
  project_id: projectId,
  cron: "",
  timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC",
  title: "",
  description: "",
  acceptance: "",
  kind: "code",
  enabled: true,
  input_block: null,
  gate_spec: "human",
  gate_code: "human",
});

function ScheduleForm({
  initial,
  projects,
  submitLabel,
  onSubmit,
  onCancel,
}: {
  initial: ScheduleInput;
  projects: Project[];
  submitLabel: string;
  onSubmit: (values: ScheduleInput) => Promise<void>;
  onCancel: () => void;
}) {
  const [values, setValues] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const set = (patch: Partial<ScheduleInput>) => setValues((v) => ({ ...v, ...patch }));
  const ready =
    values.name.trim() && values.project_id && values.cron.trim() && values.title.trim();

  const submit = async () => {
    if (busy || !ready) return;
    setBusy(true);
    setError(null);
    try {
      await onSubmit(values);
    } catch (e) {
      setError((e as Error).message);
      setBusy(false);
    }
  };

  return (
    <div className="space-y-3 rounded-xl border border-zinc-700/70 bg-zinc-950 p-4">
      <div className="grid grid-cols-2 gap-3">
        <label className="block space-y-1">
          <span className={LABEL}>Name</span>
          <input
            value={values.name}
            onChange={(e) => set({ name: e.target.value })}
            className={INPUT}
          />
        </label>
        <label className="block space-y-1">
          <span className={LABEL}>Project</span>
          <select
            value={values.project_id}
            onChange={(e) => set({ project_id: e.target.value })}
            className={INPUT}
          >
            {projects.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
        </label>
        <label className="block space-y-1">
          <span className={LABEL}>Cron (minute hour day month weekday)</span>
          <input
            value={values.cron}
            onChange={(e) => set({ cron: e.target.value })}
            placeholder="7 9 * * *"
            className={`${INPUT} font-mono`}
          />
        </label>
        <label className="block space-y-1">
          <span className={LABEL}>Timezone</span>
          <input
            value={values.timezone}
            onChange={(e) => set({ timezone: e.target.value })}
            placeholder="Europe/Amsterdam"
            className={INPUT}
          />
        </label>
      </div>
      <label className="block space-y-1">
        <span className={LABEL}>Story title (the firing date is appended)</span>
        <input
          value={values.title}
          onChange={(e) => set({ title: e.target.value })}
          maxLength={200}
          className={INPUT}
        />
      </label>
      <label className="block space-y-1">
        <span className={LABEL}>Story description</span>
        <textarea
          value={values.description}
          onChange={(e) => set({ description: e.target.value })}
          rows={5}
          className={INPUT}
        />
      </label>
      <label className="block space-y-1">
        <span className={LABEL}>Acceptance criteria</span>
        <textarea
          value={values.acceptance}
          onChange={(e) => set({ acceptance: e.target.value })}
          rows={3}
          className={INPUT}
        />
      </label>
      <label className="block space-y-1">
        <span className={LABEL}>Open pull requests: head branch prefix (empty = no input)</span>
        <input
          value={values.input_block?.head_prefix ?? ""}
          onChange={(e) =>
            set({
              input_block: e.target.value
                ? { kind: "open_pull_requests", head_prefix: e.target.value }
                : null,
            })
          }
          maxLength={100}
          placeholder="renovate/"
          className={`${INPUT} font-mono`}
        />
      </label>
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-4 text-xs text-zinc-300">
          <label className="flex items-center gap-2">
            <span className={LABEL}>Kind</span>
            <select
              value={values.kind}
              onChange={(e) => set({ kind: e.target.value as StoryKind })}
              className="rounded-md border border-zinc-700/70 bg-zinc-900 px-1.5 py-1 text-[11px] outline-none focus:border-zinc-500"
            >
              {(["code", "info", "prep"] as const).map((k) => (
                <option key={k} value={k}>
                  {k}
                </option>
              ))}
            </select>
          </label>
          {(["gate_spec", "gate_code"] as const).map((gate) => (
            <label key={gate} className="flex items-center gap-2">
              <span className={LABEL}>{gate === "gate_spec" ? "Spec gate" : "Code gate"}</span>
              <select
                value={values[gate]}
                onChange={(e) => {
                  const value = e.target.value as StoryGate;
                  set(gate === "gate_spec" ? { gate_spec: value } : { gate_code: value });
                }}
                className="rounded-md border border-zinc-700/70 bg-zinc-900 px-1.5 py-1 text-[11px] outline-none focus:border-zinc-500"
              >
                {(["human", "auto"] as const).map((g) => (
                  <option key={g} value={g}>
                    {g}
                  </option>
                ))}
              </select>
            </label>
          ))}
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={values.enabled}
              onChange={(e) => set({ enabled: e.target.checked })}
            />
            enabled
          </label>
        </div>
        <div className="flex items-center gap-2">
          <button
            onClick={onCancel}
            className="rounded-lg px-3 py-1.5 text-xs text-zinc-400 transition hover:bg-zinc-800/60 hover:text-zinc-200"
          >
            Cancel
          </button>
          <button
            onClick={submit}
            disabled={busy || !ready}
            className="rounded-lg bg-zinc-100 px-3 py-1.5 text-xs font-medium text-zinc-900 transition hover:bg-white disabled:opacity-30"
          >
            {submitLabel}
          </button>
        </div>
      </div>
      {error && <p className="text-xs text-red-400">{error}</p>}
    </div>
  );
}

/** Settings tab: the schedules, with create, edit, pause/resume and delete. */
export function SchedulesPanel() {
  const projects = useStore((s) => s.projects);
  const openStory = useStore((s) => s.openStory);
  const [schedules, setSchedules] = useState<Schedule[]>([]);
  // the id of the schedule in the form, "new" for the create form
  const [editing, setEditing] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = () =>
    api
      .listSchedules()
      .then(setSchedules)
      .catch((e: Error) => setError(e.message));
  useEffect(() => {
    void load();
  }, []);

  const run = async (action: () => Promise<unknown>) => {
    setError(null);
    try {
      await action();
    } catch (e) {
      setError((e as Error).message);
    }
    await load();
  };

  const save = async (values: ScheduleInput) => {
    if (editing === "new") await api.createSchedule(values);
    else if (editing) await api.patchSchedule(editing, values);
    setEditing(null);
    await load();
  };

  return (
    <div className="mx-auto w-full max-w-3xl space-y-3">
      <div className="flex items-start justify-between gap-3">
        <p className="text-sm leading-relaxed text-zinc-400">
          A schedule files one urgent story from its template at each cron match. A firing is
          skipped while the previous story of the schedule is still open. With a pull request prefix
          the matching open pull requests are pasted into the story; without a match no story is
          filed.
        </p>
        <button
          onClick={() => setEditing("new")}
          disabled={projects.length === 0}
          title={projects.length === 0 ? "create a project first" : undefined}
          className="shrink-0 rounded-lg bg-zinc-100 px-3 py-1.5 text-xs font-medium text-zinc-900 transition hover:bg-white disabled:opacity-30"
        >
          + Add schedule
        </button>
      </div>
      {error && <p className="text-xs text-red-400">{error}</p>}
      {editing === "new" && (
        <ScheduleForm
          initial={blank(projects[0]?.id ?? "")}
          projects={projects}
          submitLabel="Create schedule"
          onSubmit={save}
          onCancel={() => setEditing(null)}
        />
      )}
      {schedules.length === 0 && editing !== "new" && (
        <p className="text-xs text-zinc-600">No schedules yet.</p>
      )}
      {schedules.map((s) =>
        editing === s.id ? (
          <ScheduleForm
            key={s.id}
            initial={{
              name: s.name,
              project_id: s.project_id,
              cron: s.cron,
              timezone: s.timezone,
              title: s.title,
              description: s.description,
              acceptance: s.acceptance,
              kind: s.kind,
              enabled: s.enabled,
              input_block: s.input_block,
              gate_spec: s.gate_spec,
              gate_code: s.gate_code,
            }}
            projects={projects}
            submitLabel="Save schedule"
            onSubmit={save}
            onCancel={() => setEditing(null)}
          />
        ) : (
          <ScheduleRow
            key={s.id}
            schedule={s}
            projectName={projects.find((p) => p.id === s.project_id)?.name ?? s.project_id}
            onEdit={() => setEditing(s.id)}
            onToggle={() => run(() => api.patchSchedule(s.id, { enabled: !s.enabled }))}
            onDelete={() => {
              if (confirm(`Delete schedule "${s.name}"? Its stories are kept.`))
                void run(() => api.deleteSchedule(s.id));
            }}
            onOpenStory={openStory}
          />
        ),
      )}
    </div>
  );
}
