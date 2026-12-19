import React from "react";

/**
 * Subtle, non-blocking run notices: input-budget info and automatic-retry recovery.
 * Model-fallback details are intentionally NOT shown here: they are logged and exposed as metadata by the backend.
 */
export default function RunNotices({ llm, notices }) {
  const retries = llm?.retries || 0;
  const notes = [...notices.map((n) => n.message), ...(llm?.notes || [])].filter((m, i, a) => a.indexOf(m) === i);
  if (!retries && notes.length === 0) return null;

  return (
    <div className="space-y-2" aria-live="polite">
      {retries > 0 && (
        <div role="status" className="rounded-xl bg-slate-100 px-3 py-2 text-xs text-slate-600 dark:bg-slate-800/60 dark:text-slate-300">
          ↻ Recovered automatically after {retries} Gemini retr{retries === 1 ? "y" : "ies"} (temporary 503 / 504 / 429).
        </div>
      )}
      {notes.map((m) => (
        <p key={m} role="note" className="rounded-lg bg-slate-100 px-3 py-2 text-xs text-slate-500 dark:bg-slate-800/60 dark:text-slate-400">ⓘ {m}</p>
      ))}
    </div>
  );
}
