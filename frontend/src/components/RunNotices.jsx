import React from "react";

/** Non-blocking input notices (long-document handling). Runtime diagnostics are intentionally
 * not rendered here: no timings, retry counters, model/debug metadata or raw traces. */
export default function RunNotices({ notices }) {
  const notes = [...(notices || []).map((n) => n.message)].filter((m, i, a) => a.indexOf(m) === i);
  if (!notes.length) return null;
  return (
    <div className="space-y-2" aria-live="polite">
      {notes.map((m) => (
        <p key={m} role="note" className="rounded-lg bg-slate-100 px-3 py-2 text-xs text-slate-500 dark:bg-slate-800/60 dark:text-slate-400">ⓘ {m}</p>
      ))}
    </div>
  );
}
