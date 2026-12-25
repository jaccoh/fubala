import { useState } from "react";

export function InitErrorBanner({ errors }: { errors: { part: string; message: string }[] }) {
  const [dismissed, setDismissed] = useState(false);
  if (errors.length === 0 || dismissed) return null;
  return (
    <div
      role="alert"
      className="flex items-start gap-3 border-b border-red-900/60 bg-red-950/40 px-4 py-2 text-sm text-red-200"
    >
      <div className="min-w-0 flex-1">
        <div className="font-medium">Some parts of the board failed to load</div>
        <ul className="mt-1 list-disc pl-5">
          {errors.map((e) => (
            <li key={e.part}>
              <span className="font-mono">{e.part}</span>: {e.message}
            </li>
          ))}
        </ul>
      </div>
      <button
        type="button"
        onClick={() => setDismissed(true)}
        className="shrink-0 rounded px-2 py-0.5 text-red-300 hover:bg-red-900/40"
      >
        Dismiss
      </button>
    </div>
  );
}
