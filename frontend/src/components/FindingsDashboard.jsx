import React, { useMemo, useState } from "react";

const SEV_ORDER = { High: 0, Medium: 1, Low: 2 };
const SEV_STYLE = {
  High: { dot: "bg-red-500", badge: "bg-red-100 text-red-700 dark:bg-red-950 dark:text-red-300" },
  Medium: { dot: "bg-amber-500", badge: "bg-amber-100 text-amber-700 dark:bg-amber-950 dark:text-amber-300" },
  Low: { dot: "bg-yellow-400", badge: "bg-yellow-100 text-yellow-700 dark:bg-yellow-950 dark:text-yellow-300" },
};
const CAT_STYLE = {
  "Roach Motel": "bg-purple-100 text-purple-700 dark:bg-purple-950 dark:text-purple-300",
  "Forced Continuity": "bg-pink-100 text-pink-700 dark:bg-pink-950 dark:text-pink-300",
  "Hidden Costs": "bg-orange-100 text-orange-700 dark:bg-orange-950 dark:text-orange-300",
  Confirmshaming: "bg-indigo-100 text-indigo-700 dark:bg-indigo-950 dark:text-indigo-300",
  "Pre-selected Add-ons": "bg-teal-100 text-teal-700 dark:bg-teal-950 dark:text-teal-300",
  Misdirection: "bg-stone-200 text-stone-700 dark:bg-stone-800 dark:text-stone-300",
};
const GRADE_NOTE = { A: "Transparent", B: "Mostly fair", C: "Noticeable friction", D: "Heavy friction", F: "Predatory" };

const scoreColor = (s) => (s < 30 ? "#10b981" : s < 50 ? "#eab308" : s < 70 ? "#f97316" : "#ef4444");
const norm = (s) => (s || "").toLowerCase().replace(/\s+/g, " ").trim();

function overlaps(quote, text) {
  const q = norm(quote);
  const t = norm(text);
  if (!q || !t) return false;
  return q.includes(t.slice(0, 40)) || t.includes(q.slice(0, 40));
}

/** Link a finding's quote to the deterministic DOM signals that cover the same text. */
function matchSignals(finding, signals) {
  if (!signals || !signals.is_html) return [];
  const q = finding.verbatim_quote;
  const out = [];
  (signals.prechecked_checkboxes || []).forEach((c) => overlaps(q, c.label) && out.push({ tone: "red", text: `☑ Pre-checked checkbox “${c.name}”` }));
  (signals.prechecked_radios || []).forEach((c) => overlaps(q, c.label) && out.push({ tone: "red", text: `◉ Pre-selected option “${c.name}”` }));
  (signals.low_contrast_text || []).forEach((t) => {
    if (!overlaps(q, t.text)) return;
    const ratio = (t.reason.match(/[\d.]+:1/) || [t.reason])[0];
    out.push({ tone: "amber", text: `Low contrast ${ratio} (WCAG minimum 4.5:1)` });
  });
  (signals.tiny_text || []).forEach((t) => overlaps(q, t.text) && out.push({ tone: "amber", text: `Tiny font ${t.font_size}` }));
  (signals.hidden_text || []).forEach((t) => overlaps(q, t.text) && out.push({ tone: "red", text: `Hidden text (${t.reason})` }));
  (signals.confirmshaming_candidates || []).forEach((c) => overlaps(q, c.text) && out.push({ tone: "red", text: `Confirmshaming ${c.kind}` }));
  return out;
}

const TONE = {
  red: "border-red-200 bg-red-50 text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300",
  amber: "border-amber-200 bg-amber-50 text-amber-700 dark:border-amber-900 dark:bg-amber-950/40 dark:text-amber-300",
};

function ScoreGauge({ score, grade }) {
  const r = 54;
  const c = 2 * Math.PI * r;
  const arc = c * 0.75; // 270° sweep
  const color = scoreColor(score);
  return (
    <div className="relative h-44 w-44" role="img" aria-label={`Consumer Friction Score ${score} out of 100, grade ${grade}`}>
      <svg viewBox="0 0 140 140" className="h-full w-full">
        <circle cx="70" cy="70" r={r} fill="none" stroke="currentColor" strokeWidth="12" strokeLinecap="round"
          className="text-slate-200 dark:text-slate-800" strokeDasharray={`${arc} ${c}`} transform="rotate(135 70 70)" />
        <circle cx="70" cy="70" r={r} fill="none" stroke={color} strokeWidth="12" strokeLinecap="round"
          strokeDasharray={`${(arc * Math.max(score, 1)) / 100} ${c}`} transform="rotate(135 70 70)"
          style={{ transition: "stroke-dasharray 0.8s ease" }} />
      </svg>
      <div className="absolute inset-0 flex flex-col items-center justify-center">
        <span className="text-4xl font-extrabold tabular-nums" style={{ color }}>{score}</span>
        <span className="text-[11px] font-semibold uppercase tracking-wide text-slate-400">/ 100</span>
        <span className="mt-1 rounded-full px-2.5 py-0.5 text-xs font-bold text-white" style={{ background: color }}>Grade {grade}</span>
      </div>
    </div>
  );
}

function FindingCard({ finding, signals, defaultOpen }) {
  const [open, setOpen] = useState(defaultOpen);
  const sev = SEV_STYLE[finding.severity] || SEV_STYLE.Low;
  const chips = useMemo(() => matchSignals(finding, signals), [finding, signals]);
  const v = finding.verification || {};
  return (
    <article className="overflow-hidden rounded-xl border border-slate-200 dark:border-slate-800">
      <button type="button" onClick={() => setOpen(!open)} aria-expanded={open}
        className="flex w-full items-center gap-3 bg-slate-50 px-4 py-3 text-left hover:bg-slate-100 dark:bg-slate-900 dark:hover:bg-slate-800">
        <span className={`h-2.5 w-2.5 shrink-0 rounded-full ${sev.dot}`} />
        <span className="min-w-0 flex-1 font-semibold">{finding.title}</span>
        {finding.repaired && <span className="rounded-full bg-emerald-100 px-2.5 py-0.5 text-xs font-semibold text-emerald-700 dark:bg-emerald-950 dark:text-emerald-300">🔧 repaired</span>}
        <span className={`hidden rounded-full px-2.5 py-0.5 text-xs font-semibold sm:inline ${CAT_STYLE[finding.category] || CAT_STYLE.Misdirection}`}>{finding.category}</span>
        <span className={`rounded-full px-2.5 py-0.5 text-xs font-semibold ${sev.badge}`}>{finding.severity}</span>
        <span className={`text-slate-400 transition ${open ? "rotate-90" : ""}`}>›</span>
      </button>
      {open && (
        <div className="animate-fade-up space-y-3 px-4 py-4 text-sm">
          <p className="text-slate-600 dark:text-slate-300">{finding.explanation}</p>
          <div>
            <div className="label">Verbatim quote (verified against source)</div>
            <blockquote className="whitespace-pre-wrap break-words rounded-lg border-l-4 border-indigo-500 bg-indigo-50 px-3 py-2 font-mono text-xs leading-relaxed text-slate-800 dark:bg-indigo-950/40 dark:text-slate-200">
              {finding.verbatim_quote}
            </blockquote>
          </div>
          {(chips.length > 0 || finding.dom_evidence) && (
            <div>
              <div className="label">HTML / DOM evidence</div>
              <div className="flex flex-wrap gap-2">
                {chips.map((c, i) => (
                  <span key={i} className={`rounded-md border px-2 py-1 text-xs font-medium ${TONE[c.tone]}`}>{c.text}</span>
                ))}
              </div>
              {finding.dom_evidence && <code className="mt-2 block rounded-md bg-slate-100 px-2 py-1.5 text-xs dark:bg-slate-800">{finding.dom_evidence}</code>}
            </div>
          )}
          <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-400">
            <span>ID {finding.id}</span>
            <span>Model confidence {Math.round((finding.confidence ?? 0) * 100)}%</span>
            <span>Quote check: {v.method || "?"} match ({v.score ?? "?"}%)</span>
            {finding.original_quote && norm(finding.original_quote) !== norm(finding.verbatim_quote) && <span className="text-amber-500">Snapped from fuzzy match</span>}
          </div>
        </div>
      )}
    </article>
  );
}

function SignalsOverview({ signals }) {
  const [open, setOpen] = useState(false);
  if (!signals?.is_html) return null;
  const groups = [
    ["Pre-checked boxes", (signals.prechecked_checkboxes || []).map((c) => `${c.name}: ${c.label}`)],
    ["Suspicious hidden inputs", (signals.hidden_inputs || []).filter((h) => h.suspicious).map((h) => `${h.name} = ${h.value}`)],
    ["Hidden text blocks", (signals.hidden_text || []).map((t) => `[${t.reason}] ${t.text}`)],
    ["Tiny fonts", (signals.tiny_text || []).map((t) => `[${t.font_size}] ${t.text}`)],
    ["Low contrast", (signals.low_contrast_text || []).map((t) => `[${t.reason}] ${t.text}`)],
    ["Confirmshaming", (signals.confirmshaming_candidates || []).map((c) => c.text)],
  ];
  const total = groups.reduce((n, [, items]) => n + items.length, 0);
  return (
    <div className="rounded-xl border border-slate-200 dark:border-slate-800">
      <button type="button" onClick={() => setOpen(!open)} className="flex w-full items-center justify-between px-4 py-3 text-left text-sm font-semibold" aria-expanded={open}>
        <span>🧬 Deterministic DOM signals <span className="ml-1 rounded-full bg-slate-200 px-2 py-0.5 text-xs dark:bg-slate-800">{total}</span></span>
        <span className={`text-slate-400 transition ${open ? "rotate-90" : ""}`}>›</span>
      </button>
      {open && (
        <div className="space-y-3 px-4 pb-4 text-xs">
          {groups.filter(([, items]) => items.length).map(([name, items]) => (
            <div key={name}>
              <div className="label">{name}</div>
              <ul className="space-y-1">
                {items.map((it, i) => (
                  <li key={i} className="break-words rounded bg-slate-100 px-2 py-1 font-mono dark:bg-slate-800">{it}</li>
                ))}
              </ul>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

const OUTCOME = {
  dropped: ["dropped by repair", "bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300"],
  unresolved: ["unresolved (repair cap reached)", "bg-amber-100 text-amber-700 dark:bg-amber-950 dark:text-amber-300"],
  discarded: ["discarded", "bg-red-100 text-red-700 dark:bg-red-950 dark:text-red-300"],
};

/** Collapsible panel: claims the verifier rejected, and those the repair loop fixed. */
function ClaimsDrawer({ snapshot, maxRetries }) {
  const repaired = snapshot.repaired_findings || [];
  const repairedIds = new Set(repaired.map((r) => r.id));
  const droppedIds = new Set(snapshot.dropped_findings.map((d) => d.id));
  const unresolvedIds = new Set((snapshot.rejected_findings || []).map((r) => r.finding.id));

  // One row per still-rejected claim (latest failure), with how many passes it failed.
  const byId = new Map();
  snapshot.rejection_log.forEach((r) => {
    if (repairedIds.has(r.id)) return;
    const prev = byId.get(r.id);
    byId.set(r.id, { ...r, passes: (prev?.passes || 0) + 1 });
  });
  const rejected = [...byId.values()];
  const outcomeOf = (id) => (droppedIds.has(id) ? "dropped" : unresolvedIds.has(id) ? "unresolved" : "discarded");

  return (
    <div className="animate-fade-up space-y-5 rounded-xl border border-slate-200 p-4 dark:border-slate-800">
      <p className="text-sm text-slate-500">
        The deterministic verifier checks every LLM quote against your document. Failed claims get up to {maxRetries} citation-repair
        passes ({snapshot.retry_count} used); anything still unsubstantiated is dropped and never reaches the score.
      </p>

      <div>
        <div className="label">🔧 Repaired &amp; re-verified ({repaired.length})</div>
        {repaired.length === 0 && <p className="text-sm text-slate-400">No claims needed repair.</p>}
        <div className="space-y-3">
          {repaired.map((r) => (
            <div key={`${r.id}-${r.attempt}`} className="rounded-xl border border-emerald-200 p-3 dark:border-emerald-900">
              <div className="mb-2 flex flex-wrap items-center gap-2 text-sm">
                <span className="font-semibold">[{r.id}] {r.title}</span>
                <span className="rounded-full bg-emerald-100 px-2 py-0.5 text-xs font-semibold text-emerald-700 dark:bg-emerald-950 dark:text-emerald-300">repaired on loop {r.attempt}</span>
              </div>
              <div className="label">Rejected quote</div>
              <blockquote className="mb-2 whitespace-pre-wrap break-words rounded border-l-4 border-red-400 bg-red-50 px-3 py-2 font-mono text-xs text-red-900 line-through decoration-red-300 dark:bg-red-950/30 dark:text-red-200">{r.rejected_quote}</blockquote>
              <div className="label">Verified replacement</div>
              <blockquote className="whitespace-pre-wrap break-words rounded border-l-4 border-emerald-500 bg-emerald-50 px-3 py-2 font-mono text-xs text-emerald-900 dark:bg-emerald-950/30 dark:text-emerald-200">{r.repaired_quote}</blockquote>
            </div>
          ))}
        </div>
      </div>

      <div>
        <div className="label">🚫 Rejected / hallucinated ({rejected.length})</div>
        {rejected.length === 0 && <p className="text-sm text-slate-400">No claims were permanently rejected.</p>}
        <div className="space-y-3">
          {rejected.map((r) => {
            const [text, cls] = OUTCOME[outcomeOf(r.id)];
            return (
              <div key={r.id} className="rounded-xl border border-red-200 p-3 dark:border-red-900">
                <div className="flex flex-wrap items-center gap-2 text-sm">
                  <span className="font-semibold">[{r.id}] {r.title}</span>
                  <span className={`rounded-full px-2 py-0.5 text-xs font-semibold ${cls}`}>{text}</span>
                  <span className="text-xs text-slate-400">failed {r.passes} pass{r.passes === 1 ? "" : "es"}</span>
                </div>
                <blockquote className="mt-2 whitespace-pre-wrap break-words rounded border-l-4 border-red-400 bg-red-50 px-3 py-2 font-mono text-xs text-red-900 dark:bg-red-950/30 dark:text-red-200">{r.quote}</blockquote>
                <p className="mt-2 text-xs text-slate-500">{r.reason}</p>
                {snapshot.dropped_findings.filter((d) => d.id === r.id).map((d, i) => (
                  <p key={i} className="mt-1 text-xs text-slate-400">Repair note (loop {d.attempt}): {d.reason}</p>
                ))}
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
}

/** Friction score, severity breakdown, verified finding cards, rejected-claims drawer. */
export default function FindingsDashboard({ snapshot, maxRetries = 2 }) {
  const [drawer, setDrawer] = useState(false);
  if (!snapshot || snapshot.friction_score == null) return null;

  const findings = [...snapshot.verified_findings].sort((a, b) => (SEV_ORDER[a.severity] ?? 3) - (SEV_ORDER[b.severity] ?? 3));
  const sev = snapshot.severity_breakdown || {};
  const cats = Object.entries(snapshot.category_breakdown || {});
  const maxCat = Math.max(1, ...cats.map(([, n]) => n));
  const rejected = snapshot.rejection_log.length;
  const repairedCount = (snapshot.repaired_findings || []).length;

  return (
    <section className="card space-y-5" aria-labelledby="results-title">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 id="results-title" className="text-lg font-semibold">3 · Results</h2>
        <button type="button" className="btn btn-ghost" onClick={() => setDrawer(!drawer)} aria-expanded={drawer} aria-controls="claims-drawer">
          {drawer ? "▾" : "▸"} Rejected / repaired claims
          <span className="rounded-full bg-red-500 px-2 text-xs text-white">{rejected}</span>
          <span className="rounded-full bg-emerald-500 px-2 text-xs text-white">{repairedCount}</span>
        </button>
      </div>

      <div className="flex flex-col items-center gap-6 sm:flex-row sm:items-start">
        <div className="flex flex-col items-center">
          <ScoreGauge score={snapshot.friction_score} grade={snapshot.risk_grade} />
          <span className="text-sm font-medium text-slate-500">{GRADE_NOTE[snapshot.risk_grade]}</span>
          <span className="text-xs text-slate-400">Consumer Friction Score</span>
        </div>
        <div className="w-full flex-1 space-y-4">
          <div className="grid grid-cols-3 gap-3 text-center">
            {["High", "Medium", "Low"].map((s) => (
              <div key={s} className="rounded-xl bg-slate-50 p-3 dark:bg-slate-800/60">
                <div className="flex items-center justify-center gap-1.5 text-xs font-semibold text-slate-500"><span className={`h-2 w-2 rounded-full ${SEV_STYLE[s].dot}`} />{s}</div>
                <div className="text-2xl font-bold tabular-nums">{sev[s] ?? 0}</div>
              </div>
            ))}
          </div>
          {cats.length > 0 && (
            <div className="space-y-1.5">
              {cats.map(([name, n]) => (
                <div key={name} className="flex items-center gap-2 text-xs">
                  <span className="w-36 shrink-0 truncate text-slate-500">{name}</span>
                  <div className="h-2.5 flex-1 rounded-full bg-slate-100 dark:bg-slate-800">
                    <div className="h-2.5 rounded-full bg-indigo-500" style={{ width: `${(n / maxCat) * 100}%` }} />
                  </div>
                  <span className="w-4 text-right font-semibold tabular-nums">{n}</span>
                </div>
              ))}
            </div>
          )}
          <p className="text-xs text-slate-400">
            {findings.length} verified · {rejected} rejected by the verifier · {repairedCount} repaired · {snapshot.retry_count}/{maxRetries} citation-repair loop{maxRetries === 1 ? "" : "s"} used
          </p>
        </div>
      </div>

      <SignalsOverview signals={snapshot.dom_signals} />

      <div className="space-y-3">
        {findings.length === 0 ? (
          <p className="rounded-xl bg-emerald-50 p-4 text-sm text-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-300">
            ✅ No verified dark patterns found. This document looks transparent.
          </p>
        ) : (
          findings.map((f, i) => <FindingCard key={f.id} finding={f} signals={snapshot.dom_signals} defaultOpen={i === 0} />)
        )}
      </div>

      {drawer && <div id="claims-drawer"><ClaimsDrawer snapshot={snapshot} maxRetries={maxRetries} /></div>}
    </section>
  );
}
