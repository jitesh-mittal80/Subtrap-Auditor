import React from "react";

const NODES = [
  { id: "ingest_parser", label: "Ingest & parse", engine: "deterministic", blurb: "HTML / text detection, DOM signals" },
  { id: "audit_planner", label: "Audit planner", engine: "gemini", blurb: "4–6 targeted checks" },
  { id: "clause_investigator", label: "Clause investigator", engine: "gemini", blurb: "Structured findings with quotes" },
  { id: "quote_verifier", label: "Quote verifier", engine: "deterministic", blurb: "rapidfuzz anti-hallucination check" },
  { id: "citation_repair", label: "Citation repair", engine: "gemini", blurb: "Retry loop for rejected quotes" },
  { id: "risk_scorer", label: "Risk scorer", engine: "deterministic", blurb: "Friction Score & grade" },
  { id: "human_approval_gate", label: "Human approval gate", engine: "human", blurb: "Interrupt — you choose what to act on" },
  { id: "action_drafter", label: "Action drafter", engine: "gemini", blurb: "Legally grounded notice" },
];

const ENGINE_STYLE = {
  gemini: "bg-violet-100 text-violet-700 dark:bg-violet-950 dark:text-violet-300",
  deterministic: "bg-sky-100 text-sky-700 dark:bg-sky-950 dark:text-sky-300",
  human: "bg-amber-100 text-amber-700 dark:bg-amber-950 dark:text-amber-300",
};
const ENGINE_LABEL = { gemini: "Gemini", deterministic: "Python", human: "Human" };

/** Which node is expected to run after `last` (used to show the live spinner). */
function upcomingNode(last) {
  if (!last) return "ingest_parser";
  switch (last.node) {
    case "ingest_parser": return "audit_planner";
    case "audit_planner": return "clause_investigator";
    case "clause_investigator": return "quote_verifier";
    case "quote_verifier": return last.rejected > 0 && (last.attempt ?? 0) < 2 ? "citation_repair" : "risk_scorer";
    case "citation_repair": return "quote_verifier";
    case "risk_scorer": return "human_approval_gate";
    case "human_approval_gate": return "action_drafter";
    default: return null;
  }
}

function Marker({ state, index }) {
  const base = "flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-xs font-bold";
  if (state === "done") return <span className={`${base} bg-emerald-500 text-white`}>✓</span>;
  if (state === "active")
    return (
      <span className={`${base} border-2 border-indigo-500`}>
        <span className="h-4 w-4 animate-spin rounded-full border-2 border-indigo-500 border-t-transparent" />
      </span>
    );
  if (state === "paused") return <span className={`${base} animate-pulse bg-amber-500 text-white`}>⏸</span>;
  if (state === "skipped") return <span className={`${base} bg-slate-200 text-slate-400 dark:bg-slate-800`}>–</span>;
  return <span className={`${base} border border-slate-300 text-slate-400 dark:border-slate-700`}>{index + 1}</span>;
}

/** Live view of each LangGraph node as its SSE event arrives. */
export default function PipelineStepper({ events, status, maxRetries = 2 }) {
  const running = status === "running";
  const last = events[events.length - 1];
  const upcoming = running ? upcomingNode(last) : null;
  const completed = status === "completed";

  const verifierRuns = events.filter((e) => e.node === "quote_verifier");
  const totalVerified = verifierRuns.reduce((n, e) => n + (e.verified || 0), 0);
  const totalRejected = verifierRuns.reduce((n, e) => n + (e.rejected || 0), 0);
  const retries = events.filter((e) => e.node === "citation_repair").length;
  const totalRepaired = verifierRuns.reduce((n, e) => n + (e.repaired || 0), 0);

  return (
    <section className="card" aria-labelledby="pipeline-title">
      <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
        <h2 id="pipeline-title" className="text-lg font-semibold">2 · Agent pipeline</h2>
        {verifierRuns.length > 0 && (
          <div className="flex flex-wrap gap-2 text-xs font-semibold">
            <span className="rounded-full bg-emerald-100 px-3 py-1 text-emerald-700 dark:bg-emerald-950 dark:text-emerald-300">
              {totalVerified} verified / {totalRejected} rejected{totalRepaired ? ` · ${totalRepaired} repaired` : ""}
            </span>
            <span className={`rounded-full px-3 py-1 ${retries ? "bg-amber-100 text-amber-700 dark:bg-amber-950 dark:text-amber-300" : "bg-slate-100 text-slate-500 dark:bg-slate-800"}`}>
              ↻ {retries}/{maxRetries} repair loop{maxRetries === 1 ? "" : "s"}
            </span>
          </div>
        )}
      </div>

      <ol className="space-y-1">
        {NODES.map((node, i) => {
          const runs = events.filter((e) => e.node === node.id);
          const latest = runs[runs.length - 1];
          let state = "pending";
          if (runs.length) state = "done";
          else if (upcoming === node.id) state = "active";
          else if (status === "paused_for_approval" && node.id === "human_approval_gate") state = "paused";
          else if (completed) state = "skipped";

          return (
            <li key={node.id} className={`flex gap-3 rounded-xl p-2 transition ${state === "active" ? "bg-indigo-50 dark:bg-indigo-950/40" : ""} ${state === "pending" || state === "skipped" ? "opacity-60" : ""}`}>
              <div className="flex flex-col items-center">
                <Marker state={state} index={i} />
                {i < NODES.length - 1 && <span className="mt-1 w-px flex-1 bg-slate-200 dark:bg-slate-800" />}
              </div>
              <div className="min-w-0 flex-1 pb-2">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-semibold">{node.label}</span>
                  <code className="text-[11px] text-slate-400">{node.id}</code>
                  <span className={`rounded px-1.5 py-0.5 text-[10px] font-bold uppercase ${ENGINE_STYLE[node.engine]}`}>{ENGINE_LABEL[node.engine]}</span>
                  {latest?.fallback_used && (
                    <span className="rounded bg-sky-100 px-1.5 py-0.5 text-[10px] font-bold text-sky-700 dark:bg-sky-950 dark:text-sky-300" title="The primary model was overloaded; the fallback model answered">
                      🛟 {latest.model_used}
                    </span>
                  )}
                  {node.id === "citation_repair" && runs.length > 0 && (
                    <span className="rounded bg-amber-500 px-1.5 py-0.5 text-[10px] font-bold text-white">↻ {runs.length}/{maxRetries}</span>
                  )}
                  {node.id === "quote_verifier" && latest && (
                    <span className="text-[11px] font-semibold text-slate-500">
                      {runs.length > 1 ? `${runs.length} passes · ` : ""}last: {latest.verified ?? 0} ok / {latest.rejected ?? 0} rejected
                    </span>
                  )}
                </div>
                <p className={`mt-0.5 break-words text-sm ${latest?.level === "retry" ? "text-amber-600 dark:text-amber-400" : "text-slate-500 dark:text-slate-400"}`}>
                  {latest ? latest.detail : state === "paused" ? "Waiting for your approval below…" : state === "skipped" ? "Not needed for this run" : node.blurb}
                </p>
              </div>
            </li>
          );
        })}
      </ol>
    </section>
  );
}
