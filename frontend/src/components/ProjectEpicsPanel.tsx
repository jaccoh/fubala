import { useCallback, useEffect, useState, type DragEvent } from "react";

import { api } from "@/api";
import type { ProjectEpicList, ProjectEpicRow } from "@/types";

export interface ActionResult {
  error: string | null;
}

/** Run an epic action; a refusal comes back as its reason text, unchanged. */
export async function runEpicAction(call: () => Promise<unknown>): Promise<ActionResult> {
  try {
    await call();
    return { error: null };
  } catch (e) {
    return { error: (e as Error).message };
  }
}

export const isRankable = (row: ProjectEpicRow): boolean =>
  !row.is_maintenance && row.status === "open";

/** 1-based position of `id` among the rankable rows (0 when absent). */
export function rankOf(data: ProjectEpicList, id: string): number {
  return data.epics.filter(isRankable).findIndex((e) => e.id === id) + 1;
}

/** Move `id` among the rankable rows only; other rows keep their array slots. */
export function reorder(data: ProjectEpicList, id: string, targetRank: number): ProjectEpicList {
  const ranked = data.epics.filter(isRankable);
  const from = ranked.findIndex((e) => e.id === id);
  if (from < 0) return data;
  const [moved] = ranked.splice(from, 1);
  ranked.splice(Math.min(Math.max(targetRank, 1), ranked.length + 1) - 1, 0, moved);
  let i = 0;
  return { ...data, epics: data.epics.map((e) => (isRankable(e) ? ranked[i++] : e)) };
}

/** Optimistic rank flow: show the new order, call the API, reload from the response or restore. */
export async function applyRank(
  projectId: string,
  prev: ProjectEpicList,
  epicId: string,
  rank: number,
  setData: (d: ProjectEpicList) => void,
  setError: (e: string | null) => void,
): Promise<void> {
  setData(reorder(prev, epicId, rank));
  try {
    const next = await api.rankEpic(projectId, epicId, rank);
    setData(next);
    setError(null);
  } catch (e) {
    setData(prev);
    setError((e as Error).message);
  }
}

const BTN = "rounded border border-zinc-700 px-2 py-0.5 text-xs text-zinc-200 hover:bg-zinc-800";

/** Presentational list: rows in the order given, never re-sorted. */
export function ProjectEpicsList({
  data,
  onActivate,
  onClose,
  onRank,
  error,
}: {
  data: ProjectEpicList;
  onActivate: (id: string) => void;
  onClose: (id: string) => void;
  onRank?: (id: string, rank: number) => void;
  error: string | null;
}) {
  const rankable = data.epics.filter(isRankable);
  return (
    <section className="mb-3 rounded border border-zinc-800 p-3 text-xs text-zinc-300">
      <h3 className="mb-2 font-semibold text-zinc-200">
        Epics - Active {data.active_count}/{data.active_limit}
      </h3>
      {error && <p className="mb-2 text-red-300">{error}</p>}
      <ul className="space-y-1">
        {data.epics.map((e) => {
          const rank = rankOf(data, e.id);
          const drag = isRankable(e)
            ? {
                draggable: true,
                onDragStart: (ev: DragEvent<HTMLLIElement>) =>
                  ev.dataTransfer.setData("text/plain", e.id),
                onDragOver: (ev: DragEvent<HTMLLIElement>) => ev.preventDefault(),
                onDrop: (ev: DragEvent<HTMLLIElement>) => {
                  ev.preventDefault();
                  const id = ev.dataTransfer.getData("text/plain");
                  if (id && id !== e.id && rankable.some((r) => r.id === id)) onRank?.(id, rank);
                },
              }
            : {};
          return (
          <li key={e.id} className="flex flex-wrap items-center gap-2" {...drag}>
            <span className="font-medium">{e.title}</span>
            <span className="text-zinc-500">{e.state ?? e.status}</span>
            {e.is_maintenance && <span className="text-zinc-400">standing</span>}
            <span>done {e.counts.done}/{e.counts.total}</span>
            <span>in flight {e.counts.in_flight}</span>
            <span>backlog {e.counts.backlog}</span>
            <span>failed {e.counts.failed}</span>
            {e.ready_to_close && (
              <span className="rounded bg-emerald-950/80 px-1.5 text-emerald-300">
                ready to close
              </span>
            )}
            {!e.is_maintenance && e.state === "planned" && (
              <button className={BTN} onClick={() => onActivate(e.id)}>
                Activate
              </button>
            )}
            {!e.is_maintenance && e.state === "active" && (
              <button className={BTN} onClick={() => onClose(e.id)}>
                Close
              </button>
            )}
            {isRankable(e) && rank > 1 && (
              <button className={BTN} aria-label="Move up" onClick={() => onRank?.(e.id, rank - 1)}>
                Up
              </button>
            )}
            {isRankable(e) && rank < rankable.length && (
              <button className={BTN} aria-label="Move down" onClick={() => onRank?.(e.id, rank + 1)}>
                Down
              </button>
            )}
          </li>
          );
        })}
      </ul>
      {data.next_planned && (
        <p className="mt-2 flex items-center gap-2">
          <span>Next: {data.next_planned.title}</span>
          <button className={BTN} onClick={() => onActivate(data.next_planned!.id)}>
            Activate
          </button>
        </p>
      )}
    </section>
  );
}

export function ProjectEpicsPanel({ projectId }: { projectId: string }) {
  const [data, setData] = useState<ProjectEpicList | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setData(await api.listProjectEpics(projectId));
    } catch (e) {
      setError((e as Error).message);
    }
  }, [projectId]);

  useEffect(() => {
    setData(null);
    setError(null);
    void load();
  }, [load]);

  const run = async (call: () => Promise<unknown>) => {
    const r = await runEpicAction(call);
    setError(r.error);
    if (!r.error) await load();
  };

  if (!data) return error ? <p className="mb-3 text-xs text-red-300">{error}</p> : null;
  return (
    <ProjectEpicsList
      data={data}
      error={error}
      onRank={(id, r) => void applyRank(projectId, data, id, r, setData, setError)}
      onActivate={(id) => void run(() => api.activateEpic(id))}
      onClose={(id) => {
        if (window.confirm("Close this epic?")) void run(() => api.patchEpic(id, { status: "done" }));
      }}
    />
  );
}
