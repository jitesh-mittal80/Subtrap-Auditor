import React from "react";

const NODES = [
  { id: "ingest_parser", label: "Ingest & parse", engine: "deterministic", blurb: "HTML / text detection, DOM signals" },
  { id: "audit_planner", label: "Audit planner", engine: "gemini", engines: ["llm"], blurb: "4–6 targeted checks (Gemini)" },
  { id: "deterministic_investigator", label: "Rule-based investigator", engine: "deterministic", engines: ["python"], blurb: "Deterministic rule + DOM findings (Python)" },
  { id: "clause_investigator", label: "Clause investigator (Gemini)", engine: "gemini", engines: ["llm"], blurb: "Structured findings with quotes (Gemini)" },
  { id: "quote_verifier", label: "Quote verifier", engine: "deterministic", blurb: "Grounds every quote in the source text" },
  { id: "citation_repair", label: "Citation repair (Gemini LLM)", engine: "gemini", blurb: "Gemini LLM relocation of failed quotes" },
  { id: "risk_scorer", label: "Risk scorer", engine: "deterministic", blurb: "Friction Score & grade" },
  { id: "human_approval_gate", label: "Human approval gate", engine: "human", blurb: "Interrupt — you choose what to act on" },
  { id: "action_drafter", label: "Action drafter", engine: "gemini", blurb: "Notice drafted from verified quotes" },
];

const ENGINE_STYLE = {
  gemini: "bg-violet-100 text-violet-700 dark:bg-violet-950 dark:text-violet-300",
  deterministic: "bg-sky-100 text-sky-700 dark:bg-sky-950 dark:text-sky-300",
  human: "bg-amber-100 text-amber-700 dark:bg-amber-950 dark:text-amber-300",
};
const ENGINE_LABEL = { gemini: "Gemini LLM", deterministic: "Python", human: "Human" };

/** Nodes rendered for the selected engine: the rule-based investigator is exclusive to
 *  `python` runs and the Gemini planner/investigator pair to `llm` runs. */
function visibleNodes(engine) {
  return NODES.filter((n) => !n.engines || n.engines.includes(engine)).map((n) => {
    if (n.id === "citation_repair") {
      return engine === "python"
        ? { ...n, label: "Citation repair (Python)", engine: "deterministic", blurb: "Deterministic snapping of shifted quotes" }
        : n;
    }
    if (n.id === "action_drafter") {
      return engine === "python"
        ? { ...n, engine: "deterministic", blurb: "Notice assembled deterministically from verified quotes" }
        : { ...n, engine: "gemini", blurb: "Gemini drafts the notice from verified quotes" };
    }
    return n;
  });
}

/** Which node is expected to run after `last` (used to show the live spinner). */
function upcomingNode(last, engine) {
  if (!last) return engine === "python" ? "deterministic_investigator" : "audit_planner";
  switch (last.node) {
    case "ingest_parser": return engine === "python" ? "deterministic_investigator" : "audit_planner";
    case "audit_planner": return "clause_investigator";
    case "clause_investigator": return "quote_verifier";
    case "deterministic_investigator": return "quote_verifier";
    case "quote_verifier": return last.rejected > 0 ? "citation_repair" : "risk_scorer";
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

/** Live view of each audit stage as its progress event arrives. */
export default function PipelineStepper({ events, status, engine = "llm", cached = false }) {
  const nodes = visibleNodes(engine);
  const running = status === "running";
  const last = events[events.length - 1];
  const upcoming = running ? upcomingNode(last, engine) : null;
  const completed = status === "completed";

  return (
    <section className="card" aria-labelledby="pipeline-title">
      <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
        <h2 id="pipeline-title" className="text-lg font-semibold">2 · Audit pipeline</h2>
        <div className="flex flex-wrap gap-2 text-xs font-semibold">
          <span className="rounded-full bg-slate-100 px-3 py-1 text-slate-600 dark:bg-slate-800 dark:text-slate-300">
            {engine === "python" ? "Python rules engine" : "Gemini-assisted engine"}
          </span>
          {cached && (
            <span className="rounded-full bg-emerald-100 px-3 py-1 text-emerald-700 dark:bg-emerald-950 dark:text-emerald-300">
              served from saved result
            </span>
          )}
        </div>
      </div>

      <ol className="space-y-1">
        {nodes.map((node, i) => {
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
                {i < nodes.length - 1 && <span className="mt-1 w-px flex-1 bg-slate-200 dark:bg-slate-800" />}
              </div>
              <div className="min-w-0 flex-1 pb-2">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-semibold">{node.label}</span>
                  <code className="text-[11px] text-slate-400">{node.id}</code>
                  <span className={`rounded px-1.5 py-0.5 text-[10px] font-bold uppercase ${ENGINE_STYLE[node.engine]}`}>{ENGINE_LABEL[node.engine]}</span>
                </div>
                <p className={`mt-0.5 break-words text-sm ${latest?.level === "retry" ? "text-amber-600 dark:text-amber-400" : "text-slate-500 dark:text-slate-400"}`}>
                  {latest ? latest.detail : state === "paused" ? "Waiting for your approval below…" : state === "skipped" ? "Not used for this run" : node.blurb}
                </p>
              </div>
            </li>
          );
        })}
      </ol>
    </section>
  );
}
