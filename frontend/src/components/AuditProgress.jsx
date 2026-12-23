import React from "react";

const TONE = {
  thread: "text-slate-500",
  notice: "text-amber-600 dark:text-amber-400",
  node: "text-slate-600 dark:text-slate-300",
  result: "text-emerald-600 dark:text-emerald-400",
  status: "text-emerald-600 dark:text-emerald-400",
  error: "text-red-600 dark:text-red-400",
  closed: "text-slate-400",
  ping: "text-slate-400",
};

function fmt(ts) {
  if (!ts) return "";
  try {
    return new Date(ts * 1000).toLocaleTimeString();
  } catch {
    return "";
  }
}

/**
 * Live WebSocket progress feed. Every entry mirrors a real backend execution event
 * (LangGraph node completion or a terminal status); nothing here is fabricated.
 */
export default function AuditProgress({ messages, status }) {
  if (!messages.length) return null;
  const running = status === "running";
  return (
    <section className="card" aria-labelledby="ws-title">
      <div className="mb-2 flex items-center justify-between">
        <h2 id="ws-title" className="text-sm font-semibold">Live progress (WebSocket)</h2>
        <span className={`rounded-full px-2 py-0.5 text-[10px] font-bold ${
          running ? "bg-indigo-100 text-indigo-700 dark:bg-indigo-950 dark:text-indigo-300" : "bg-slate-200 text-slate-600 dark:bg-slate-800"
        }`}>{running ? "streaming" : "ended"}</span>
      </div>
      <ol className="max-h-56 space-y-1 overflow-y-auto pr-1 text-xs" aria-live="polite">
        {messages.map((m, i) => (
          <li key={`${m.type}-${m.ts}-${i}`} className={`flex gap-2 ${TONE[m.type] || "text-slate-500"}`}>
            <span className="w-16 shrink-0 tabular-nums text-slate-400">{fmt(m.ts)}</span>
            <span className="min-w-0 flex-1 break-words">
              {m.type === "node" && (m.message || m.data?.detail || "stage completed")}
              {m.type === "thread" && "Audit initialized."}
              {m.type === "notice" && (m.data?.message || "")}
              {m.type === "result" && "Full report received — rendering results."}
              {m.type === "status" && `Audit ${m.data?.status || ""} (${m.data?.verified ?? 0} verified findings).`}
              {m.type === "error" && (m.data?.message || "The audit failed.")}
              {m.type === "closed" && "Progress stream closed."}
            </span>
          </li>
        ))}
      </ol>
    </section>
  );
}
