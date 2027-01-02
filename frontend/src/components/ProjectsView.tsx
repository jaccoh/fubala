import { useState } from "react";

import { RepoLiveRows } from "@/components/LiveBadge";
import { FolderPicker } from "@/components/FolderPicker";
import { ProjectBrief } from "@/components/ProjectBrief";
import { ProjectDigest } from "@/components/ProjectDigest";
import { ProjectReview } from "@/components/ProjectReview";
import { ProjectScope } from "@/components/ProjectScope";
import { api } from "@/api";
import { useStore } from "@/store";
import type { PostMergeOnRed, PostMergeRun, Project, ProjectDelivery, ProjectForge, RegenerateRule, StoryExecution, StoryGate } from "@/types";

type PatchBody = Parameters<ReturnType<typeof useStore.getState>["patchProject"]>[1];
type PatchFn = (id: string, body: PatchBody) => Promise<unknown>;

/** Run a PATCH and surface the backend's message (a 400 `detail`) unchanged;
 *  a successful patch clears it. */
export async function patchWithError(
  patch: PatchFn,
  id: string,
  body: PatchBody,
  setError: (message: string | null) => void,
): Promise<void> {
  try {
    await patch(id, body);
    setError(null);
  } catch (e) {
    setError((e as Error).message);
  }
}

/** Forge change: PATCH `forge` together with the local pr_* values that
 *  differ from the project (Azure DevOps validates them in the same call). */
export function changeForge(
  patch: PatchFn,
  project: Project,
  next: ProjectForge,
  pr: Pick<PatchBody, "pr_api_base" | "pr_web_base" | "pr_repo" | "pr_base_branch" | "pr_token_file">,
  setError: (message: string | null) => void,
): Promise<void> {
  const body: PatchBody = { forge: next };
  for (const k of ["pr_api_base", "pr_web_base", "pr_repo", "pr_base_branch", "pr_token_file"] as const) {
    if ((pr[k] || "") !== (project[k] ?? "")) body[k] = pr[k] || undefined;
  }
  return patchWithError(patch, project.id, body, setError);
}

/** Post-merge fields: PATCH only what differs from the project. A cleared
 *  command goes out as "" (undefined would drop the key and never clear). */
export function commitPostMerge(
  patch: PatchFn,
  project: Project,
  command: string,
  onRed: PostMergeOnRed,
  setError: (message: string | null) => void,
): Promise<void> | undefined {
  const body: PatchBody = {};
  if (command !== (project.post_merge_command ?? "")) body.post_merge_command = command;
  if (onRed !== (project.post_merge_on_red ?? "alert")) body.post_merge_on_red = onRed;
  if (!Object.keys(body).length) return undefined;
  return patchWithError(patch, project.id, body, setError);
}

const POST_MERGE_COLOR: Record<PostMergeRun["status"], string> = {
  green: "text-emerald-400",
  red: "text-red-400",
  running: "text-sky-400",
  interrupted: "text-amber-400",
};

/** Last post-merge run: status, short sha, finish time, output tail (text only). */
export function PostMergeStatus({ run }: { run: PostMergeRun }) {
  return (
    <div className="mt-2 text-xs text-zinc-400">
      <div className="flex items-center gap-2">
        <span className={`font-semibold ${POST_MERGE_COLOR[run.status]}`}>{run.status}</span>
        <span className="font-mono">{run.head_sha.slice(0, 7)}</span>
        <span>{run.finished_at ?? "running"}</span>
      </div>
      {run.output_tail && (
        <details className="mt-1">
          <summary className="cursor-pointer text-zinc-500">Output tail</summary>
          <pre className="mt-1 max-h-60 overflow-auto rounded bg-zinc-950 p-2 text-[11px] whitespace-pre-wrap">
            {run.output_tail}
          </pre>
        </details>
      )}
    </div>
  );
}

type ResumeFn = (id: string, body: { by: string; reason: string }) => Promise<unknown>;

/** Resume a paused landing; a failure (e.g. 409 detail) goes to setError unchanged. */
export async function resumeLanding(
  apiFn: ResumeFn,
  projectId: string,
  reason: string,
  refresh: () => Promise<unknown>,
  setError: (message: string | null) => void,
): Promise<void> {
  try {
    await apiFn(projectId, { by: "local", reason: reason.trim() });
    await refresh();
    setError(null);
  } catch (e) {
    setError((e as Error).message);
  }
}

export function LandingPauseBanner({
  project,
  onError = () => {},
}: {
  project: Project;
  onError?: (message: string | null) => void;
}) {
  const refresh = useStore((s) => s.refreshProjects);
  const [reason, setReason] = useState("");
  return (
    <div className="mb-3 rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-amber-200">
      <p className="font-semibold">
        Landing paused
        {project.landing_pause_head ? ` at ${project.landing_pause_head.slice(0, 7)}` : ""}
      </p>
      {project.landing_pause_reason && <p className="mt-1">{project.landing_pause_reason}</p>}
      <div className="mt-2 flex items-center gap-2">
        <input
          value={reason}
          onChange={(e) => setReason(e.target.value)}
          placeholder="Reason"
          className="flex-1 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-zinc-500"
        />
        <button
          disabled={!reason.trim()}
          onClick={() => resumeLanding(api.resumeLanding, project.id, reason, refresh, onError)}
          className="rounded-lg bg-amber-500/20 px-3 py-1.5 font-semibold text-amber-200 hover:bg-amber-500/30 disabled:opacity-40"
        >
          Resume landing
        </button>
      </div>
    </div>
  );
}

export function ProjectCard({ project }: { project: Project }) {
  const patchStore = useStore((s) => s.patchProject);
  const [error, setError] = useState<string | null>(null);
  const patchProject = (id: string, body: PatchBody) => patchWithError(patchStore, id, body, setError);
  const [forge, setForge] = useState<ProjectForge>(project.forge ?? "gitea");
  const deleteProject = useStore((s) => s.deleteProject);
  const [extras, setExtras] = useState(project.extra_paths.join("\n"));
  const [name, setName] = useState(project.name);
  const [root, setRoot] = useState(project.root);
  const [verify, setVerify] = useState(project.verify_command ?? "");
  const [postMerge, setPostMerge] = useState(project.post_merge_command ?? "");
  const [onRed, setOnRed] = useState<PostMergeOnRed>(project.post_merge_on_red ?? "alert");
  const [executor, setExecutor] = useState<StoryExecution>(project.executor ?? "internal");
  const [delivery, setDelivery] = useState<ProjectDelivery>(project.delivery ?? "merge");
  const [protectedGlobs, setProtectedGlobs] = useState(project.protected_globs ?? "");
  const [frozenGlobs, setFrozenGlobs] = useState(project.frozen_globs ?? "");
  const [regenRules, setRegenRules] = useState<RegenerateRule[]>(project.regenerate_on_conflict ?? []);
  const [maxDiff, setMaxDiff] = useState(String(project.auto_max_diff_lines ?? 400));
  const [prApiBase, setPrApiBase] = useState(project.pr_api_base ?? "");
  const [prWebBase, setPrWebBase] = useState(project.pr_web_base ?? "");
  const [prRepo, setPrRepo] = useState(project.pr_repo ?? "");
  const [prBaseBranch, setPrBaseBranch] = useState(project.pr_base_branch ?? "");
  const [prTokenFile, setPrTokenFile] = useState(project.pr_token_file ?? "");
  const [browsing, setBrowsing] = useState(false);
  const dirty = name !== project.name || root !== project.root;

  const commit = () => {
    const extra_paths = extras
      .split("\n")
      .map((p) => p.trim())
      .filter(Boolean);
    const body: Parameters<typeof patchProject>[1] = { extra_paths };
    if (name !== project.name) body.name = name;
    if (root !== project.root) body.root = root;
    if ((verify || "") !== (project.verify_command ?? "")) body.verify_command = verify;
    if ((prApiBase || "") !== (project.pr_api_base ?? "")) body.pr_api_base = prApiBase || undefined;
    if ((prWebBase || "") !== (project.pr_web_base ?? "")) body.pr_web_base = prWebBase || undefined;
    if ((prRepo || "") !== (project.pr_repo ?? "")) body.pr_repo = prRepo || undefined;
    if ((prBaseBranch || "") !== (project.pr_base_branch ?? "")) body.pr_base_branch = prBaseBranch || undefined;
    if ((prTokenFile || "") !== (project.pr_token_file ?? "")) body.pr_token_file = prTokenFile || undefined;
    if (forge !== (project.forge ?? "gitea")) body.forge = forge;
    patchProject(project.id, body);
  };

  const postMergeInactive =
    project.merge_train &&
    (project.post_merge_command ?? "").trim() !== "" &&
    project.post_merge_active === false;

  /** Executor is a toggle, not a blur-commit field: it flips the default for
   *  every inherit-story in the project (read-time resolution on the server),
   *  so a misclick should not silently rewrite the board's routing. */
  const setProjectExecutor = (next: StoryExecution) => {
    if (next === (project.executor ?? "internal")) return;
    setExecutor(next);
    patchProject(project.id, { executor: next });
  };

  /** Same immediate-commit semantics as executor: delivery changes where
   *  approved code lands, and a stray blur should not flip it. */
  const setProjectDelivery = (next: ProjectDelivery) => {
    if (next === (project.delivery ?? "merge")) return;
    setDelivery(next);
    patchProject(project.id, { delivery: next });
  };

  /** Gate defaults: immediate-commit like executor/delivery — flipping the
   *  default re-routes future stories only, never existing ones. */
  const setProjectGate = (field: "default_gate_spec" | "default_gate_code", next: StoryGate) => {
    if (next === (project[field] ?? "human")) return;
    patchProject(project.id, { [field]: next });
  };

  /** Blur-committed glob lists + diff cap for the CODE auto gate. */
  const commitGates = () => {
    const body: Parameters<typeof patchProject>[1] = {};
    if ((protectedGlobs || "") !== (project.protected_globs ?? ""))
      body.protected_globs = protectedGlobs;
    if ((frozenGlobs || "") !== (project.frozen_globs ?? ""))
      body.frozen_globs = frozenGlobs;
    const rules = regenRules.filter((r) => r.glob.trim() || r.command.trim());
    if (JSON.stringify(rules) !== JSON.stringify(project.regenerate_on_conflict ?? []))
      body.regenerate_on_conflict = rules;
    const parsed = Number.parseInt(maxDiff, 10);
    const nextMax = Number.isFinite(parsed) && parsed >= 0 ? parsed : 400;
    if (String(nextMax) !== String(project.auto_max_diff_lines ?? 400)) {
      setMaxDiff(String(nextMax));
      body.auto_max_diff_lines = nextMax;
    }
    if (Object.keys(body).length) patchProject(project.id, body);
  };

  return (
    <div className="rounded-xl border border-zinc-800/80 bg-zinc-900/40 p-4">
      {project.landing_paused && <LandingPauseBanner project={project} onError={setError} />}
      {project.live?.repos.length ? <RepoLiveRows live={project.live} /> : null}
      <div className="flex flex-wrap items-center gap-2">
        <input
          value={name}
          onChange={(e) => setName(e.target.value)}
          onBlur={commit}
          className="min-w-40 flex-1 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 text-sm font-medium text-zinc-200 outline-none focus:border-zinc-500"
        />
        <span
          className={`rounded-full px-2 py-0.5 text-[10px] font-medium ${
            project.root_is_repo
              ? "bg-emerald-950/80 text-emerald-300"
              : "bg-zinc-800 text-zinc-400"
          }`}
          title={project.root_is_repo ? "git repo — worktree isolation available" : "not a git repo"}
        >
          {project.root_is_repo ? "git ✓" : "no git"}
        </span>
        <span className="text-[11px] text-zinc-500">{project.story_count} stories</span>
        <button
          onClick={() => confirm(`Delete project "${project.name}"? Stories are kept, unassigned.`) && deleteProject(project.id)}
          className="ml-auto text-[11px] text-zinc-600 transition hover:text-red-400"
        >
          delete
        </button>
      </div>

      <label className="mt-3 flex items-center gap-2">
        <span className="w-14 shrink-0 text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
          root
        </span>
        <input
          value={root}
          onChange={(e) => setRoot(e.target.value)}
          onBlur={commit}
          className="flex-1 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 font-mono text-xs text-zinc-200 outline-none focus:border-zinc-500"
        />
        <button
          onClick={() => setBrowsing(true)}
          className="shrink-0 rounded-lg border border-zinc-700 px-2 py-1.5 text-[11px] text-zinc-300 transition hover:bg-zinc-800"
          title="Browse the filesystem to set this project's folder"
        >
          Browse…
        </button>
        {!project.root_exists && (
          <span className="text-[10px] text-amber-400">path missing</span>
        )}
      </label>

      <label className="mt-2 block">
        <span className="text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
          extra allowed paths (one per line — the soft guardrail's approved exits)
        </span>
        <textarea
          rows={Math.max(2, extras.split("\n").length)}
          value={extras}
          onChange={(e) => setExtras(e.target.value)}
          onBlur={commit}
          spellCheck={false}
          placeholder={"/etc/ssl/certs\n../shared-libs"}
          className="mt-1 w-full resize-y rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-zinc-500"
        />
      </label>

      <label className="mt-2 block">
        <span className="text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
          verify command override (empty = app default)
        </span>
        <input
          value={verify ?? ""}
          onChange={(e) => setVerify(e.target.value)}
          onBlur={commit}
          spellCheck={false}
          placeholder="e.g. cd backend_root && uv run pytest -q"
          className="mt-1 w-full rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-zinc-500"
        />
        {project.verify_command_set === false && (
          <span className="mt-1 block text-[10px] text-amber-400">
            No verify command: the automatic code gate leaves every code story to a human.
          </span>
        )}
      </label>

      <label className="mt-2 block">
        <span className="text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
          post-merge command
        </span>
        {postMergeInactive && (
          <span className="ml-2 text-[10px] text-amber-400">inactive: merge train is on</span>
        )}
        <input
          value={postMerge}
          onChange={(e) => setPostMerge(e.target.value)}
          onBlur={() => commitPostMerge(patchStore, project, postMerge, onRed, setError)}
          spellCheck={false}
          placeholder="e.g. make smoke"
          className="mt-1 w-full rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-zinc-500"
        />
        <span className="mt-1 block text-[10px] text-zinc-500">
          Runs on the default branch after a story lands; empty = off; not used while the merge train is on.
        </span>
      </label>

      <label className="mt-2 flex items-center gap-2">
        <span className="w-14 shrink-0 text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
          on red
        </span>
        <select
          value={onRed}
          onChange={(e) => {
            const next = e.target.value as PostMergeOnRed;
            setOnRed(next);
            commitPostMerge(patchStore, project, project.post_merge_command ?? "", next, setError);
          }}
          className="flex-1 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-zinc-500"
        >
          <option value="alert">alert</option>
          <option value="pause_landing">pause_landing</option>
        </select>
      </label>
      {project.post_merge && <PostMergeStatus run={project.post_merge} />}

      <label className="mt-2 flex items-center gap-2">
        <span className="w-14 shrink-0 text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
          executor
        </span>
        <select
          value={executor}
          onChange={(e) => setProjectExecutor(e.target.value as StoryExecution)}
          className="flex-1 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-zinc-500"
          title="internal: Fubala's own pipeline runs this project's stories. headless: the CODE stage runs via the Claude Code CLI in the story worktree; spec, verify, review and gates are unchanged. Stories with their own explicit setting override this default; existing stories are never rewritten — inheritance is resolved at read time."
        >
          <option value="internal">internal — Fubala runner (spec → review → coder)</option>
          <option value="headless">headless — Claude Code CLI runs the CODE stage</option>
        </select>
      </label>

      <label className="mt-2 flex items-center gap-2">
        <span className="w-14 shrink-0 text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
          enabled
        </span>
        <input
          type="checkbox"
          checked={project.enabled}
          onChange={(e) => patchProject(project.id, { enabled: e.target.checked })}
          title="A disabled project's queued stories are not picked up; running stories finish."
        />
      </label>

      <label className="mt-2 flex items-center gap-2">
        <span className="w-14 shrink-0 text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
          code graph
        </span>
        <input
          type="checkbox"
          checked={!!project.code_graph_enabled}
          onChange={(e) => patchProject(project.id, { code_graph_enabled: e.target.checked })}
          title="code-review-graph: an impact report at every code review, and a code graph MCP server for CLI sessions. Graph data lives outside the repo."
        />
        <span className="shrink-0 text-[10px] text-zinc-500">
          impact report at every code review; the MCP server applies to CLI sessions only
        </span>
      </label>

      <label className="mt-2 flex items-center gap-2">
        <span className="w-14 shrink-0 text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
          delivery
        </span>
        <select
          value={delivery}
          onChange={(e) => setProjectDelivery(e.target.value as ProjectDelivery)}
          className="flex-1 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-zinc-500"
          title="merge: approving merges the story branch into this project's root checkout (the original behavior). push: approving pushes the branch fubala/<story> to the remote and — when all four PR fields are set — opens a Gitea pull request. The root checkout is never touched."
        >
          <option value="merge">merge — into the project root checkout</option>
          <option value="push">push — branch to remote (+ optional Gitea PR)</option>
        </select>
        {delivery === "push" && (
          <span className="shrink-0 text-[10px] text-amber-400/80">no self-update</span>
        )}
      </label>

      <div className="mt-2 space-y-2 rounded-lg border border-zinc-800/60 bg-zinc-950/40 p-2.5">
        <p className="text-[10px] leading-relaxed text-zinc-500">
          Gates decide who approves this project&apos;s new stories: a human, or
          machine checks. Changing a default never re-routes stories that
          already exist — the gate is stamped at create.
        </p>
        <div className="flex flex-wrap items-center gap-2">
          <label className="flex flex-1 items-center gap-2">
            <span className="w-14 shrink-0 text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
              spec gate
            </span>
            <select
              value={project.default_gate_spec ?? "human"}
              onChange={(e) =>
                setProjectGate("default_gate_spec", e.target.value as StoryGate)
              }
              className="flex-1 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2 py-1.5 text-xs text-zinc-200 outline-none focus:border-zinc-500"
              title="Default SPEC gate for new stories in this project: human = the operator approves after the AI review; auto = machine checks only (AI review approved and no human rejection ever recorded on the story), any failed check parks the story at the human gate."
            >
              <option value="human">human (default)</option>
              <option value="auto">auto — machine checks</option>
            </select>
          </label>
          <label className="flex flex-1 items-center gap-2">
            <span className="w-14 shrink-0 text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
              code gate
            </span>
            <select
              value={project.default_gate_code ?? "human"}
              onChange={(e) =>
                setProjectGate("default_gate_code", e.target.value as StoryGate)
              }
              className="flex-1 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2 py-1.5 text-xs text-zinc-200 outline-none focus:border-zinc-500"
              title="Default CODE gate for new stories in this project: human = the operator approves after verify + AI code review; auto = machine checks only (verify green, AI review approved, no protected/frozen paths, diff within the cap, and no human rejection ever recorded), any failed check parks the story at the human gate."
            >
              <option value="human">human (default)</option>
              <option value="auto">auto — machine checks</option>
            </select>
          </label>
        </div>
        <label className="flex items-center gap-2">
          <span className="w-24 shrink-0 text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
            protected
          </span>
          <input
            value={protectedGlobs}
            onChange={(e) => setProtectedGlobs(e.target.value)}
            onBlur={commitGates}
            spellCheck={false}
            placeholder="backend/app/auth.py, .gitea/"
            className="flex-1 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-zinc-500"
            title="Comma-separated globs. A diff touching any of these paths fails the CODE auto gate's no_protected_paths check and parks the story at the human gate. A directory name also matches everything below it."
          />
        </label>
        <label className="flex items-center gap-2">
          <span className="w-24 shrink-0 text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
            frozen
          </span>
          <input
            value={frozenGlobs}
            onChange={(e) => setFrozenGlobs(e.target.value)}
            onBlur={commitGates}
            spellCheck={false}
            placeholder="docs/, docker/"
            className="flex-1 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-zinc-500"
            title="Comma-separated globs. A diff touching any of these paths fails the CODE auto gate's no_frozen_paths check and parks the story at the human gate. Use this for paths an auto story must never touch at all."
          />
        </label>
        <div className="flex items-start gap-2">
          <span className="w-24 shrink-0 pt-1.5 text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
            regenerate
          </span>
          <div className="flex flex-1 flex-col gap-1">
            {regenRules.map((rule, i) => (
              <div key={i} className="flex gap-1">
                <input
                  value={rule.glob}
                  onChange={(e) =>
                    setRegenRules(regenRules.map((r, j) => (j === i ? { ...r, glob: e.target.value } : r)))
                  }
                  onBlur={commitGates}
                  spellCheck={false}
                  placeholder="tests/fixtures/**"
                  className="w-2/5 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-zinc-500"
                  title="Glob of conflicted files that are regenerated instead of hand-merged."
                />
                <input
                  value={rule.command}
                  onChange={(e) =>
                    setRegenRules(regenRules.map((r, j) => (j === i ? { ...r, command: e.target.value } : r)))
                  }
                  onBlur={commitGates}
                  spellCheck={false}
                  placeholder="make golden"
                  className="flex-1 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-zinc-500"
                  title="Command run once in the merged worktree; its output replaces the conflicted files."
                />
                <button
                  type="button"
                  onClick={() => {
                    const next = regenRules.filter((_, j) => j !== i);
                    setRegenRules(next);
                    patchProject(project.id, {
                      regenerate_on_conflict: next.filter((r) => r.glob.trim() || r.command.trim()),
                    });
                  }}
                  className="rounded-lg border border-zinc-700/70 px-2 text-xs text-zinc-400 hover:text-zinc-200"
                >
                  remove
                </button>
              </div>
            ))}
            <button
              type="button"
              onClick={() => setRegenRules([...regenRules, { glob: "", command: "" }])}
              className="self-start rounded-lg border border-zinc-700/70 px-2 py-1 text-xs text-zinc-400 hover:text-zinc-200"
            >
              add rule
            </button>
          </div>
        </div>
        <label className="flex items-center gap-2">
          <span className="w-24 shrink-0 text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
            max diff
          </span>
          <input
            type="number"
            min={0}
            value={maxDiff}
            onChange={(e) => setMaxDiff(e.target.value)}
            onBlur={commitGates}
            className="w-24 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-zinc-500"
            title="Cap on added+removed diff lines for the CODE auto gate (diff_within_max). A bigger diff parks the story at the human gate. 0 = no cap."
          />
          <span className="text-[10px] text-zinc-500">
            lines (added+removed; 0 = no cap)
          </span>
        </label>
      </div>

      <label className="mt-2 flex items-center gap-2">
        <span className="w-14 shrink-0 text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
          forge
        </span>
        <select
          value={forge}
          onChange={(e) => {
            const next = e.target.value as ProjectForge;
            setForge(next);
            void changeForge(
              patchStore,
              project,
              next,
              { pr_api_base: prApiBase, pr_web_base: prWebBase, pr_repo: prRepo, pr_base_branch: prBaseBranch, pr_token_file: prTokenFile },
              setError,
            );
          }}
          className="flex-1 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 text-xs text-zinc-200 outline-none focus:border-zinc-500"
          title="Which forge the pull request fields talk to."
        >
          <option value="gitea">Gitea</option>
          <option value="azure_devops">Azure DevOps</option>
          <option value="github">GitHub</option>
          <option value="bitbucket">Bitbucket</option>
        </select>
      </label>

      {delivery === "push" && (
        <div className="mt-2 space-y-2 rounded-lg border border-zinc-800/60 bg-zinc-950/40 p-2.5">
          <p className="text-[10px] leading-relaxed text-zinc-500">
            All four fields filled → approving also opens a pull request on
            Gitea. Leave any blank for push-only (no PR). The token file is a
            path on this machine; its contents are read at approval time and
            never stored or logged.
          </p>
          <label className="flex items-center gap-2">
            <span className="w-20 shrink-0 text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
              {forge === "azure_devops" ? "Organization URL" : "api base"}
            </span>
            <input
              value={prApiBase}
              onChange={(e) => setPrApiBase(e.target.value)}
              onBlur={commit}
              spellCheck={false}
              placeholder="https://git.example.com"
              className="flex-1 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-zinc-500"
            />
          </label>
          <label className="flex items-center gap-2">
            <span className="w-20 shrink-0 text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
              web base
            </span>
            <input
              value={prWebBase}
              onChange={(e) => setPrWebBase(e.target.value)}
              onBlur={commit}
              spellCheck={false}
              placeholder="optional public URL for PR links"
              className="flex-1 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-zinc-500"
            />
          </label>
          <label className="flex items-center gap-2">
            <span className="w-20 shrink-0 text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
              {forge === "azure_devops" ? "Project/Repository" : "repo"}
            </span>
            <input
              value={prRepo}
              onChange={(e) => setPrRepo(e.target.value)}
              onBlur={commit}
              spellCheck={false}
              placeholder={
                forge === "azure_devops"
                  ? "Project/Repository"
                  : forge === "bitbucket"
                    ? "workspace/repo"
                    : "owner/name"
              }
              className="flex-1 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-zinc-500"
            />
          </label>
          <label className="flex items-center gap-2">
            <span className="w-20 shrink-0 text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
              base branch
            </span>
            <input
              value={prBaseBranch}
              onChange={(e) => setPrBaseBranch(e.target.value)}
              onBlur={commit}
              spellCheck={false}
              placeholder="main"
              className="flex-1 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-zinc-500"
            />
          </label>
          <label className="flex items-center gap-2">
            <span className="w-20 shrink-0 text-[10px] font-semibold tracking-wide text-zinc-500 uppercase">
              token file
            </span>
            <input
              value={prTokenFile}
              onChange={(e) => setPrTokenFile(e.target.value)}
              onBlur={commit}
              spellCheck={false}
              placeholder="/etc/fubala/gitea-token"
              className="flex-1 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-zinc-500"
            />
          </label>
          <div className="flex flex-wrap items-center gap-2 pt-1">
            <button
              onClick={() =>
                patchProject(project.id, { merge_train: !project.merge_train })
              }
              className={`rounded-lg px-2.5 py-1 text-[11px] font-medium transition ${
                project.merge_train
                  ? "bg-emerald-950/80 text-emerald-300 hover:bg-emerald-900/70"
                  : "bg-zinc-800 text-zinc-400 hover:bg-zinc-700"
              }`}
              title={
                "Merge train: gate-approved stories are batched into ONE pull " +
                "request per window; CI runs once per batch, a red batch gets " +
                "one flake re-run and is then bisected. Needs push delivery " +
                "and all four pr_* fields."
              }
            >
              {project.merge_train ? "train on" : "train off"}
            </button>
            <button
              onClick={() =>
                patchProject(project.id, {
                  land_job: project.land_job === false,
                })
              }
              className={`rounded-lg px-2.5 py-1 text-[11px] font-medium transition ${
                project.land_job === false
                  ? "bg-emerald-950/80 text-emerald-300 hover:bg-emerald-900/70"
                  : "bg-zinc-800 text-zinc-400 hover:bg-zinc-700"
              }`}
              title={
                "false = this repo has no CI land job; Fubala merges a green, " +
                "up-to-date PR at once. Gitea only; ignored for Azure DevOps " +
                "(async merge completion)."
              }
            >
              {project.land_job === false ? "land job off" : "land job on"}
            </button>
            <label className="flex items-center gap-1.5">
              <span className="text-[10px] text-zinc-500">window</span>
              <input
                type="number"
                min={1}
                defaultValue={String(project.train_window_s ?? 300)}
                onBlur={(e) => {
                  const parsed = Number.parseInt(e.target.value, 10);
                  const next = Number.isFinite(parsed) && parsed >= 1 ? parsed : 300;
                  if (next !== (project.train_window_s ?? 300)) {
                    patchProject(project.id, { train_window_s: next });
                  }
                }}
                className="w-16 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2 py-1 text-xs text-zinc-200 outline-none focus:border-zinc-500"
                title="Seconds a forming batch waits for more members before it flushes"
              />
              <span className="text-[10px] text-zinc-500">s</span>
            </label>
            <label className="flex items-center gap-1.5">
              <span className="text-[10px] text-zinc-500">max</span>
              <input
                type="number"
                min={1}
                defaultValue={String(project.train_max ?? 6)}
                onBlur={(e) => {
                  const parsed = Number.parseInt(e.target.value, 10);
                  const next = Number.isFinite(parsed) && parsed >= 1 ? parsed : 6;
                  if (next !== (project.train_max ?? 6)) {
                    patchProject(project.id, { train_max: next });
                  }
                }}
                className="w-16 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2 py-1 text-xs text-zinc-200 outline-none focus:border-zinc-500"
                title="Members at which a forming batch flushes immediately"
              />
            </label>
          </div>
        </div>
      )}

      {error && <p className="mt-1 text-[11px] text-red-400">{error}</p>}

      <ProjectBrief project={project} />
      <ProjectScope project={project} />
      <ProjectDigest project={project} />
      <ProjectReview project={project} />

      {dirty && <p className="mt-1 text-[11px] text-amber-400/80">changes apply on blur</p>}

      {browsing && (
        <FolderPicker
          startPath={root}
          onCancel={() => setBrowsing(false)}
          onPick={(path) => {
            setBrowsing(false);
            setRoot(path);
            if (name === project.name) {
              setName(path.split("/").filter(Boolean).pop() ?? name);
            }
            patchProject(project.id, { root: path });
          }}
        />
      )}
    </div>
  );
}

export function ProjectsView() {
  const projects = useStore((s) => s.projects);
  const createProject = useStore((s) => s.createProject);
  const setView = useStore((s) => s.setView);
  const [name, setName] = useState("");
  const [root, setRoot] = useState("");
  const [busy, setBusy] = useState(false);
  const [browsing, setBrowsing] = useState(false);

  const submit = async () => {
    if (!name.trim() || !root.trim() || busy) return;
    setBusy(true);
    try {
      await createProject({ name: name.trim(), root: root.trim() });
      setName("");
      setRoot("");
    } catch (e) {
      alert((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="flex h-12 shrink-0 items-center justify-between border-b border-zinc-800/70 px-4">
        <h1 className="text-sm font-medium text-zinc-300">
          Projects <span className="ml-2 text-xs text-zinc-500">{projects.length}</span>
        </h1>
        <button
          onClick={() => setView("board")}
          className="rounded-lg px-3 py-1.5 text-xs text-zinc-400 transition hover:bg-zinc-800/60 hover:text-zinc-200"
        >
          ← Back to board
        </button>
      </header>

      <div className="min-h-0 flex-1 overflow-y-auto px-4 py-6">
        <div className="mx-auto w-full max-w-3xl space-y-3">
          <p className="text-sm leading-relaxed text-zinc-400">
            A project is a workspace (zcode-style): its root directory is the
            agent's guardrail — file tools, the coder's worktree, and merges all
            live inside it. Escaping to other paths requires a live permission
            you grant (per mode in Application settings). Approved exits are
            remembered as extra allowed paths.
          </p>

          {projects.map((p) => (
            <ProjectCard key={p.id} project={p} />
          ))}

          <div className="rounded-xl border border-dashed border-zinc-700 p-4">
            <h3 className="mb-2 text-xs font-semibold tracking-wide text-zinc-500 uppercase">
              Add project
            </h3>
            <div className="flex flex-wrap gap-2">
              <input
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="Name"
                className="w-40 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-zinc-500"
              />
              <input
                value={root}
                onChange={(e) => setRoot(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && submit()}
                placeholder="/absolute/path/to/repo"
                className="min-w-64 flex-1 rounded-lg border border-zinc-700/70 bg-zinc-900 px-2.5 py-1.5 font-mono text-xs text-zinc-200 placeholder-zinc-600 outline-none focus:border-zinc-500"
              />
              <button
                onClick={() => setBrowsing(true)}
                className="rounded-lg border border-zinc-700 px-2.5 py-1.5 text-xs text-zinc-300 transition hover:bg-zinc-800"
              >
                Browse…
              </button>
              <button
                onClick={submit}
                disabled={!name.trim() || !root.trim() || busy}
                className="rounded-lg bg-zinc-100 px-3 py-1.5 text-xs font-medium text-zinc-900 transition hover:bg-white disabled:opacity-30"
              >
                Add
              </button>
            </div>
          {browsing && (
            <FolderPicker
              onCancel={() => setBrowsing(false)}
              onPick={(path) => {
                setBrowsing(false);
                setRoot(path);
                if (!name.trim()) setName(path.split("/").filter(Boolean).pop() ?? "");
              }}
            />
          )}
          </div>
        </div>
      </div>
    </div>
  );
}
