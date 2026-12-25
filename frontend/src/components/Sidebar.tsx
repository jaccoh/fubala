import { useEffect, useState } from "react";

import { api, isUnauthorized } from "@/api";
import logo from "@/assets/fubala-logo-dark.svg";
import { NewProjectModal } from "@/components/ProjectPicker";
import { useStore } from "@/store";

export function Sidebar({ onSignIn }: { onSignIn: () => void }) {
  const view = useStore((s) => s.view);
  const models = useStore((s) => s.models);
  const stories = useStore((s) => s.stories);
  const [creatingProject, setCreatingProject] = useState(false);
  const setView = useStore((s) => s.setView);

  const [role, setRole] = useState<string | null>(null);
  useEffect(() => {
    api.whoami().then(
      (w) => setRole(w.role),
      (e) => {
        if (isUnauthorized(e)) useStore.setState({ authRequired: true });
        setRole(null);
      },
    );
  }, []);

  const keyed = models?.providers.filter((p) => p.configured).length ?? 0;
  const total = models?.providers.length ?? 0;
  const active = stories.filter((s) => s.status === "in_progress").length;

  return (
    <aside className="flex w-64 shrink-0 flex-col border-r border-zinc-800/70 bg-zinc-900/40">
      <div className="flex items-center gap-2 px-4 pt-4 pb-3">
        <img src={logo} alt="Fubala" className="h-12 w-auto" />
        <span className="rounded bg-zinc-800 px-1.5 py-0.5 text-[10px] font-medium tracking-wide text-zinc-400 uppercase">
          phase 1
        </span>
      </div>

      <div className="flex-1 overflow-y-auto px-3 pb-3">
        <div className="space-y-1.5 rounded-lg bg-zinc-800/30 p-3 text-xs text-zinc-400">
          <p className="text-[11px] font-semibold tracking-wide text-zinc-500 uppercase">
            Stories
          </p>
          <p>{stories.length} total</p>
          <p className="flex items-center gap-1.5">
            {active > 0 && (
              <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-sky-400" />
            )}
            {active} running
          </p>
          <p>
            {stories.filter((s) => s.status === "ai_review" || s.status === "human_review").length}{" "}
            awaiting review
          </p>
        </div>
        <div className="mt-3 space-y-2">
          <button
            onClick={() => setCreatingProject(true)}
            className="w-full rounded-lg border border-dashed border-zinc-700 px-2 py-1.5 text-left text-xs text-zinc-400 transition hover:border-zinc-500 hover:text-zinc-200"
          >
            ＋ New project…
          </button>
          <button
            onClick={() => setView("projects")}
            className="w-full rounded-lg px-2 py-1 text-left text-[11px] text-zinc-600 transition hover:text-zinc-300"
          >
            manage projects →
          </button>
        </div>
      </div>

      <div className="border-t border-zinc-800/70 px-3 py-3">
        {role !== null && (
          <div className="mb-2 flex items-center justify-between px-3 text-xs text-zinc-500">
            <span>
              role: <span className="text-zinc-300">{role}</span>
            </span>
            {role !== "human" && (
              <button
                onClick={onSignIn}
                className="rounded-md border border-zinc-700 px-2 py-0.5 text-[11px] text-zinc-300 hover:bg-zinc-800"
              >
                Sign in
              </button>
            )}
          </div>
        )}
        <button
          onClick={() => setView(view === "settings" ? "board" : "settings")}
          className="flex w-full items-center justify-between rounded-lg px-3 py-2 text-sm text-zinc-400 transition hover:bg-zinc-800/40 hover:text-zinc-200"
        >
          <span>⚙ Providers</span>
          <span className="text-xs text-zinc-500">
            {keyed}/{total} keyed
          </span>
        </button>
      </div>

      {creatingProject && (
        <NewProjectModal
          onCancel={() => setCreatingProject(false)}
          onCreated={() => setCreatingProject(false)}
        />
      )}
    </aside>
  );
}
