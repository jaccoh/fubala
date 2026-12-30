import { useEffect, useState } from "react";

import { api } from "@/api";
import type { AskRow, MyWorkItem, MyWorkResponse } from "@/types";

const STORAGE_KEY = "fubala.myWorkAs";
const REFRESH_MS = 60_000;

/** Known kinds; any other kind renders its raw string. */
const KIND_LABELS: Record<string, string> = {
  owner_wait: "Question",
  doubtful_facts: "Doubtful facts",
  memory_question: "Question",
};

export function formatAge(ageH: number | null): string {
  if (ageH === null || ageH === undefined) return "";
  return ageH >= 72 ? `${Math.floor(ageH / 24)}d` : `${ageH.toFixed(1)}h`;
}

export function MyWorkRow({ item }: { item: MyWorkItem }) {
  return (
    <li className="py-1 text-xs text-zinc-300">
      <span className="mr-2 rounded bg-zinc-800 px-1.5 py-0.5 text-zinc-400">
        {KIND_LABELS[item.kind] ?? item.kind}
      </span>
      {item.project && <span className="mr-2 text-zinc-500">{item.project}</span>}
      {item.link ? (
        <a href={item.link} className="mr-2 text-sky-400 hover:underline">
          {item.title}
        </a>
      ) : (
        <span className="mr-2">{item.title}</span>
      )}
      {item.action && <span className="mr-2 text-zinc-400">{item.action}</span>}
      {item.age_h !== null && <span className="mr-2 text-zinc-500">{formatAge(item.age_h)}</span>}
      {item.stale && <span className="text-amber-300">stale</span>}
      {(item.kind === "owner_wait" || item.kind === "doubtful_facts") && item.detail && (
        <p className="mt-0.5 whitespace-pre-line text-zinc-400">{item.detail}</p>
      )}
      {item.facts && (
        <ul className="mt-0.5 ml-3 text-zinc-400">
          {item.facts.map((f) => (
            <li key={f.id}>
              <span className="mr-2 text-zinc-500">{f.kind}</span>
              <span className="mr-2">{f.text}</span>
              {f.source !== undefined && (
                <span className="mr-2 text-zinc-500">
                  {f.id}, {f.source}, {f.date ?? "no date"}
                </span>
              )}
              {f.quote && <span className="mr-2">&ldquo;{f.quote}&rdquo;</span>}
              {(f.story_ids ?? (f.story_id ? [f.story_id] : [])).map((id) => (
                <a
                  key={id}
                  href={`/board?story=${id}`}
                  className="mr-2 text-sky-400 hover:underline"
                >
                  source story
                </a>
              ))}
            </li>
          ))}
        </ul>
      )}
    </li>
  );
}

function AskList({ title, rows }: { title: string; rows: AskRow[] }) {
  if (rows.length === 0) return null;
  return (
    <div className="mt-2">
      <h3 className="text-sm font-medium text-zinc-200">{title}</h3>
      <ul>
        {rows.map((r) => (
          <li key={r.id} className="py-1 text-xs text-zinc-300">
            <span className="mr-2 rounded bg-zinc-800 px-1.5 py-0.5 text-zinc-400">{r.state}</span>
            <a href={`/board?${r.kind}=${r.id}`} className="mr-2 text-sky-400 hover:underline">
              {r.title}
            </a>
            {r.state_detail && <span className="mr-2 text-zinc-400">{r.state_detail}</span>}
            <span className="text-zinc-500">idle {r.idle_days}d</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

export function MyWorkView({
  data,
  error,
}: {
  data: MyWorkResponse | null;
  error: string | null;
}) {
  return (
    <div>
      {error && <p className="mt-1 text-xs text-red-400">{error}</p>}
      {data && (
        <div className="mt-2">
          <h3 className="text-sm font-medium text-zinc-200">
            {data.view === "owner" ? "Waiting on you" : "My work"}
          </h3>
          {data.items.length === 0 ? (
            <p className="text-xs text-zinc-500">Nothing waits</p>
          ) : (
            <ul>
              {data.items.map((item, i) => (
                <MyWorkRow key={i} item={item} />
              ))}
            </ul>
          )}
          <AskList title="Your asks" rows={data.your_asks ?? []} />
          <AskList title="Finished asks" rows={data.finished_asks ?? []} />
        </div>
      )}
    </div>
  );
}

function readName(): string {
  try {
    return localStorage.getItem(STORAGE_KEY) ?? "";
  } catch {
    return "";
  }
}

export default function MyWorkPanel() {
  const [name, setName] = useState(readName);
  const [data, setData] = useState<MyWorkResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const trimmed = name.trim();
    if (!trimmed) {
      setData(null);
      setError(null);
      return;
    }
    let live = true;
    const load = () => {
      api
        .myWork(trimmed)
        .then((d) => {
          if (!live) return;
          setData(d);
          setError(null);
        })
        .catch((e: unknown) => {
          if (!live) return;
          setError(e instanceof Error ? e.message : String(e));
          setData(null);
        });
    };
    load();
    const id = setInterval(load, REFRESH_MS);
    return () => {
      live = false;
      clearInterval(id);
    };
  }, [name]);

  const onChange = (v: string) => {
    setName(v);
    try {
      localStorage.setItem(STORAGE_KEY, v);
    } catch {
      /* storage unavailable: keep the name in memory only */
    }
  };

  return (
    <section className="mb-3">
      <label className="flex items-center gap-2 text-xs text-zinc-400">
        View as
        <input
          value={name}
          onChange={(e) => onChange(e.target.value)}
          className="rounded border border-zinc-700 bg-zinc-900 px-2 py-0.5 text-zinc-200"
        />
      </label>
      {name.trim() && <MyWorkView data={data} error={error} />}
    </section>
  );
}
