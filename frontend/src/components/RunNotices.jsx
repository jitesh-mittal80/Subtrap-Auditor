import React from "react";

/** Subtle, non-blocking run metadata: input-budget notices, retry recovery and the model used. */
export default function RunNotices({ llm, notices, status }) {
  const done = status === "completed" || status === "paused_for_approval";
  const retries = llm?.retries || 0;
  const notes = [...notices.map((n) => n.message), ...(llm?.notes || [])].filter((m, i, a) => a.indexOf(m) === i);
  if (!retries && notes.length === 0 && !(done && llm?.model_used)) return null;

  return (
    <div className="space-y-2" aria-live="polite">
      {retries > 0 && (
        <div role="status" className="rounded-xl bg-slate-100 px-3 py-2 text-xs text-slate-600 dark:bg-slate-800/60 dark:text-slate-300">
          ↻ Recovered automatically after {retries} Gemini retr{retries === 1 ? "y" : "ies"} (temporary 503 / 504 / 429).
        </div>
      )}
      {!retries && done && llm?.model_used && (
        <p className="text-xs text-slate-400">Model: {llm.model_used}</p>
      )}
      {notes.map((m) => (
        <p key={m} role="note" className="rounded-lg bg-slate-100 px-3 py-2 text-xs text-slate-500 dark:bg-slate-800/60 dark:text-slate-400">ⓘ {m}</p>
      ))}
    </div>
  );
}
