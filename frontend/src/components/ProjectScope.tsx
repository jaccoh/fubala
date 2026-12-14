import { useCallback, useEffect, useState } from "react";

import { api } from "@/api";
import type { Project, ProjectScope as Scope } from "@/types";

const BUTTON =
  "rounded-lg border border-zinc-700 px-2 py-1 text-[11px] text-zinc-300 transition hover:bg-zinc-800 disabled:opacity-30";
const LABEL = "text-[10px] font-semibold tracking-wide text-zinc-500 uppercase";
const AREA =
  "w-full resize-y rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-zinc-500";

const FIELDS = [
  ["in_scope", "In scope (what this project is for)"],
  ["out_of_scope", "Out of scope (explicitly not)"],
  ["boundaries", "Boundaries (repos, clusters, hosts, paths the work may touch)"],
] as const;

type Draft = Pick<Scope, "in_scope" | "out_of_scope" | "boundaries">;

/** The project's scope: owner-written and versioned. Saves are PUTs against
 *  the version the editor started from; only a human may write (an agent
 *  gets a 403 whose detail is shown as is). */
export function ProjectScope({ project }: { project: Project }) {
  const [open, setOpen] = useState(false);
  const [scope, setScope] = useState<Scope | null>(null);
  const [draft, setDraft] = useState<Draft>({ in_scope: "", out_of_scope: "", boundaries: "" });
  const [baseVersion, setBaseVersion] = useState(0);
  const [conflict, setConflict] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const current = await api.getProjectScope(project.id);
      setScope(current);
      setDraft({
        in_scope: current.in_scope,
        out_of_scope: current.out_of_scope,
        boundaries: current.boundaries,
      });
      setBaseVersion(current.version);
      setConflict(false);
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    }
  }, [project.id]);

  useEffect(() => {
    void load();
  }, [load]);

  const save = async () => {
    setBusy(true);
    try {
      const result = await api.putProjectScope(project.id, {
        ...draft,
        base_version: baseVersion,
        author: "ui",
      });
      if (result.ok) {
        setScope(result.scope);
        setBaseVersion(result.scope.version);
        setConflict(false);
      } else {
        setConflict(true);
      }
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mt-2 rounded-lg border border-zinc-800/60 bg-zinc-950/40 p-2.5">
      <div className="flex flex-wrap items-center gap-2">
        <button onClick={() => setOpen(!open)} className={LABEL}>
          {open ? "▾" : "▸"} scope
        </button>
        {scope && (
          <span className="text-[10px] text-zinc-500">
            {scope.version ? `v${scope.version} by ${scope.author || "-"}` : "no scope"}
          </span>
        )}
      </div>
      {open && (
        <div className="mt-2 space-y-2">
          {error && <p className="text-[11px] text-red-400">{error}</p>}
          {conflict && (
            <div className="flex items-center gap-2 rounded-lg border border-amber-700/60 bg-amber-950/30 p-2">
              <p className="text-[11px] text-amber-300">
                The scope changed elsewhere since you started from v{baseVersion}. Reload to
                continue.
              </p>
              <button onClick={() => void load()} disabled={busy} className={BUTTON}>
                Reload (discard my edit)
              </button>
            </div>
          )}
          {FIELDS.map(([key, label]) => (
            <label key={key} className="block space-y-1">
              <span className={LABEL}>{label}</span>
              <textarea
                rows={4}
                value={draft[key]}
                onChange={(e) => setDraft({ ...draft, [key]: e.target.value })}
                spellCheck={false}
                className={AREA}
              />
            </label>
          ))}
          <button onClick={() => void save()} disabled={busy || conflict} className={BUTTON}>
            Save
          </button>
        </div>
      )}
    </div>
  );
}
