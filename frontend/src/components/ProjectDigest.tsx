import { useCallback, useEffect, useState } from "react";

import { api } from "@/api";
import type {
  DigestGateDecisions,
  DigestStory,
  Project,
  ProjectDigest as Digest,
} from "@/types";
import { buildUrl } from "@/url";

const BUTTON =
  "rounded-lg border border-zinc-700 px-2 py-1 text-[11px] text-zinc-300 transition hover:bg-zinc-800 disabled:opacity-30";
const LABEL = "text-[10px] font-semibold tracking-wide text-zinc-500 uppercase";

const tier = (t: number | null) => (t == null ? "t?" : `t${t}`);

/** Who decided at the gates this week: counts and one linked row each. */
export function GateDecisions({ data }: { data: DigestGateDecisions }) {
  const { roles } = data;
  return (
    <section>
      <p className={LABEL}>Gate decisions (7 days)</p>
      <p>
        owner {roles.human}, agent {roles.agent}, automatic {roles.auto}, shared token{" "}
        {roles.legacy}, role not recorded {roles.not_recorded}; verify overridden{" "}
        {data.overrides}, review skipped {data.review_skipped}
      </p>
      {data.decisions.map((d) => (
        <p key={d.event_id}>
          <a
            className="underline hover:text-zinc-100"
            href={buildUrl("board", d.story_id, null, null)}
          >
            {d.title}
          </a>{" "}
          <span className="text-zinc-500">
            {d.gate} gate: {d.text}, {new Date(d.at).toLocaleString()}
          </span>
        </p>
      ))}
    </section>
  );
}

/** What happened in a project over the last 24 h, plus the batched list of
 *  proposed stories. Release and decline are human-only on the server; an
 *  agent's 403 detail is shown inline. */
export function ProjectDigest({ project }: { project: Project }) {
  const [open, setOpen] = useState(false);
  const [digest, setDigest] = useState<Digest | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    const since = new Date(Date.now() - 24 * 3600 * 1000).toISOString();
    try {
      setDigest(await api.getProjectDigest(project.id, since));
    } catch (e) {
      setError((e as Error).message);
    }
  }, [project.id]);

  useEffect(() => {
    void load();
  }, [load]);

  const act = async (run: () => Promise<unknown>) => {
    setBusy(true);
    try {
      await run();
      setError(null);
      await load();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const decline = (s: DigestStory) => {
    const reason = window.prompt(`Decline "${s.title}": reason?`)?.trim();
    if (!reason) {
      setError("a decline needs a reason");
      return;
    }
    void act(() => api.declineProposal(s.id, reason));
  };

  const proposals = digest?.proposals ?? [];

  return (
    <div className="mt-2 rounded-lg border border-zinc-800/60 bg-zinc-950/40 p-2.5">
      <div className="flex flex-wrap items-center gap-2">
        <button onClick={() => setOpen(!open)} className={LABEL}>
          {open ? "▾" : "▸"} digest (24 h)
        </button>
        {digest && (
          <span className="text-[10px] text-zinc-500">
            {digest.stories.length} new, {digest.tier_moves.length} tier moves,{" "}
            {proposals.length} proposed
          </span>
        )}
        <button onClick={() => void load()} disabled={busy} className={BUTTON}>
          reload
        </button>
      </div>
      {error && <p className="mt-1 text-[11px] text-red-400">{error}</p>}
      {open && digest && (
        <div className="mt-2 space-y-3 text-[11px] text-zinc-300">
          <section>
            <p className={LABEL}>New stories</p>
            {digest.stories.length === 0 && <p className="text-zinc-500">none</p>}
            {digest.stories.map((s) => (
              <p key={s.id}>
                {tier(s.tier)} {s.title}{" "}
                <span className="text-zinc-500">
                  {s.tier_reason ? `(${s.tier_reason}) ` : ""}by {s.creator}
                  {s.tier_decided_by ? `, decided by ${s.tier_decided_by}` : ""},{" "}
                  {new Date(s.created_at).toLocaleString()}
                </span>
              </p>
            ))}
          </section>
          <section>
            <p className={LABEL}>Tier moves</p>
            {digest.tier_moves.length === 0 && <p className="text-zinc-500">none</p>}
            {digest.tier_moves.map((m, i) => (
              <p key={`${m.story_id}-${i}`}>
                {m.title}: {tier(m.from)} to {tier(m.to)}{" "}
                <span className="text-zinc-500">
                  {m.reason ? `(${m.reason}) ` : ""}
                  {new Date(m.at).toLocaleString()}
                </span>
              </p>
            ))}
          </section>
          <section>
            <p className={LABEL}>Scope verdicts</p>
            <p>
              in_scope {digest.scope_verdicts.in_scope}, out_of_scope{" "}
              {digest.scope_verdicts.out_of_scope}, scope_growth{" "}
              {digest.scope_verdicts.scope_growth}
            </p>
          </section>
          {digest.gate_decisions && <GateDecisions data={digest.gate_decisions} />}
          <section>
            <p className={LABEL}>Proposals</p>
            {proposals.length === 0 && <p className="text-zinc-500">none</p>}
            {proposals.map((s) => (
              <div key={s.id} className="flex flex-wrap items-center gap-2 py-0.5">
                <span className="min-w-0 flex-1">
                  {tier(s.tier)} {s.title}{" "}
                  <span className="text-zinc-500">
                    {s.tier_reason ? `(${s.tier_reason}) ` : ""}by {s.creator}
                  </span>
                  {s.proposal_grows && (
                    <span className="block text-zinc-400">grows: {s.proposal_grows}</span>
                  )}
                  {s.proposal_why && (
                    <span className="block text-zinc-400">why: {s.proposal_why}</span>
                  )}
                  {s.proposal_unlocks && s.proposal_unlocks.length > 0 && (
                    <span className="block text-zinc-400">
                      unlocks: {s.proposal_unlocks.join(", ")}
                    </span>
                  )}
                </span>
                <button
                  disabled={busy}
                  className={BUTTON}
                  onClick={() => void act(() => api.releaseProposal(s.id))}
                >
                  Release
                </button>
                <button disabled={busy} className={BUTTON} onClick={() => decline(s)}>
                  Decline
                </button>
              </div>
            ))}
          </section>
        </div>
      )}
    </div>
  );
}
