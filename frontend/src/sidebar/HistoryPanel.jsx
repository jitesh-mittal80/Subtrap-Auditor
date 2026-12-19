import React, { useState } from "react";

const STATUS = {
  completed: ["Done", "bg-emerald-100 text-emerald-700 dark:bg-emerald-950 dark:text-emerald-300"],
  paused_for_approval: ["Awaiting approval", "bg-amber-100 text-amber-700 dark:bg-amber-950 dark:text-amber-300"],
  running: ["Running", "bg-indigo-100 text-indigo-700 dark:bg-indigo-950 dark:text-indigo-300"],
  error: ["Failed", "bg-red-100 text-red-700 dark:bg-red-950 dark:text-red-300"],
  interrupted: ["Interrupted", "bg-slate-200 text-slate-600 dark:bg-slate-800 dark:text-slate-300"],
};

const scoreTone = (s) =>
  s < 30 ? "text-emerald-600 dark:text-emerald-400" : s < 50 ? "text-yellow-600 dark:text-yellow-400" : s < 70 ? "text-orange-600 dark:text-orange-400" : "text-red-600 dark:text-red-400";

function timeAgo(iso) {
  const secs = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 1000));
  if (secs < 60) return "just now";
  const mins = Math.round(secs / 60);
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.round(mins / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.round(hours / 24);
  return days < 30 ? `${days}d ago` : new Date(iso).toLocaleDateString();
}

/** History section: previous audits from this browser. Receives the shared sidebar context as `ctx`. */
export default function HistoryPanel({ ctx }) {
  const { history, activeThreadId, runningThreadId, onOpenHistory, onDeleteHistory, onClearHistory } = ctx;
  const [confirmClear, setConfirmClear] = useState(false);

  if (history.length === 0) {
    return (
      <p className="px-1 text-sm text-slate-500 dark:text-slate-400">
        No audits yet. Paste a policy and run an audit — it will appear here so you can reopen it later.
      </p>
    );
  }

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between px-1">
        <span className="text-xs text-slate-500">{history.length} saved in this browser</span>
        {confirmClear ? (
          <span className="flex items-center gap-2 text-xs">
            <button type="button" className="font-semibold text-red-600 hover:underline dark:text-red-400" onClick={() => { onClearHistory(); setConfirmClear(false); }}>Confirm clear</button>
            <button type="button" className="text-slate-500 hover:underline" onClick={() => setConfirmClear(false)}>Cancel</button>
          </span>
        ) : (
          <button type="button" className="text-xs text-slate-500 hover:text-red-600 hover:underline dark:hover:text-red-400" onClick={() => setConfirmClear(true)}>Clear all</button>
        )}
      </div>

      <ul className="space-y-2" aria-label="Audit history">
        {history.map((e) => {
          const state = e.status === "running" && e.thread_id !== runningThreadId ? "interrupted" : e.status;
          const [label, tone] = STATUS[state] || STATUS.interrupted;
          const active = e.thread_id === activeThreadId;
          return (
            <li key={e.thread_id} className={`group relative rounded-xl border transition ${active ? "border-indigo-400 bg-indigo-50 dark:border-indigo-700 dark:bg-indigo-950/40" : "border-slate-200 hover:bg-slate-50 dark:border-slate-800 dark:hover:bg-slate-800/50"}`}>
              <button type="button" onClick={() => onOpenHistory(e)} className="block w-full rounded-xl p-3 pr-9 text-left" aria-current={active ? "true" : undefined}>
                <span className="block truncate text-sm font-semibold">{e.title || "Untitled audit"}</span>
                {e.snippet && <span className="mt-0.5 line-clamp-2 block break-words text-xs text-slate-500 dark:text-slate-400">{e.snippet}</span>}
                <span className="mt-2 flex flex-wrap items-center gap-1.5 text-[11px]">
                  <span className={`rounded-full px-2 py-0.5 font-semibold ${tone}`}>{label}</span>
                  {typeof e.friction_score === "number" && (
                    <span className={`font-bold tabular-nums ${scoreTone(e.friction_score)}`} title="Consumer Friction Score">
                      {e.friction_score}/100{e.risk_grade ? ` · ${e.risk_grade}` : ""}
                    </span>
                  )}
                  {e.fallback_used && (
                    <span className="rounded-full bg-sky-100 px-2 py-0.5 font-semibold text-sky-700 dark:bg-sky-950 dark:text-sky-300" title="A fallback model answered part of this run">fallback</span>
                  )}
                  <span className="text-slate-400">{timeAgo(e.updated_at || e.created_at)}</span>
                </span>
              </button>
              <button
                type="button"
                onClick={() => onDeleteHistory(e.thread_id)}
                className="absolute right-1.5 top-1.5 rounded-md p-1 text-slate-400 hover:bg-slate-200 hover:text-red-600 focus:opacity-100 dark:hover:bg-slate-700 md:opacity-0 md:group-hover:opacity-100"
                aria-label={`Delete “${e.title || "audit"}” from history`}
                title="Delete from history"
              >
                ✕
              </button>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
