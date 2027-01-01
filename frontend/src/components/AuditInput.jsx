import React from "react";

const ENGINE_META = {
  python: { label: "Python rules (deterministic)", blurb: "Rule + DOM analysis only: identical inputs always produce identical findings, scores and grades. Works even when Gemini AI is off." },
  llm: { label: "Gemini LLM assist", blurb: "Gemini plans the audit and extracts findings; deterministic Python code verifies every quote, aggregates and grades the results." },
};

/**
 * Input card: engine selector, text area, model choice (LLM engine only) and run controls.
 * No API-key field: the Gemini key is configured server-side only. Runtime diagnostics
 * (timings, retry counters, raw traces) are deliberately not part of this UI.
 */
export default function AuditInput({
  text, onTextChange, engine, onEngineChange, models, model, onModelChange,
  running, onRun, onCancel, inputBudget = 12000, geminiEnabled = true, hasServerKey = false,
  forceRerun, onForceRerun,
}) {
  const blank = !text.trim();
  const llmBlocked = engine === "llm" && (!geminiEnabled || !hasServerKey);

  return (
    <section className="card space-y-4" aria-labelledby="input-title">
      <h2 id="input-title" className="text-lg font-semibold">1 · Paste a policy or checkout page</h2>

      <textarea
        className="input h-56 resize-y font-mono text-xs leading-relaxed"
        placeholder="Paste Terms of Service, pricing / checkout text, or raw HTML…"
        value={text}
        onChange={(e) => onTextChange(e.target.value)}
        disabled={running}
        spellCheck={false}
        aria-label="Policy text or HTML"
      />

      {text.length > inputBudget && (
        <p className="rounded-lg bg-slate-100 px-3 py-2 text-xs text-slate-500 dark:bg-slate-800/60 dark:text-slate-400" role="note">
          ⓘ Long input ({text.length.toLocaleString()} characters): deterministic checks run on the full text; long documents are
          processed in sections of up to {inputBudget.toLocaleString()} characters.
        </p>
      )}

      <fieldset className="space-y-2">
        <legend className="label">Audit engine</legend>
        <div className="grid gap-3 sm:grid-cols-2">
          {["python", "llm"].map((id) => (
            <label
              key={id}
              className={`flex cursor-pointer items-start gap-3 rounded-xl border p-3 text-sm transition ${
                engine === id
                  ? "border-indigo-500 bg-indigo-50 dark:bg-indigo-950/40"
                  : "border-slate-200 hover:bg-slate-50 dark:border-slate-800 dark:hover:bg-slate-800/60"
              }`}
            >
              <input
                type="radio"
                name="audit-engine"
                className="mt-1 h-4 w-4 accent-indigo-600"
                value={id}
                checked={engine === id}
                onChange={() => onEngineChange(id)}
                disabled={running}
              />
              <span className="min-w-0">
                <span className="block font-semibold">{ENGINE_META[id].label}</span>
                <span className="mt-0.5 block text-xs text-slate-500">{ENGINE_META[id].blurb}</span>
              </span>
            </label>
          ))}
        </div>
      </fieldset>

      {engine === "llm" && (
        <div className="grid gap-3 sm:grid-cols-2">
          <div>
            <label className="label" htmlFor="model">Gemini model</label>
            <select id="model" className="input" value={model} onChange={(e) => onModelChange(e.target.value)} disabled={running}>
              {models.map((m) => (
                <option key={m} value={m}>{m}</option>
              ))}
            </select>
          </div>
          <div className="flex items-end">
            <p className="text-xs text-slate-500">
              The key and every Gemini call stay on the server. Overloads surface as retryable errors — no fallback model is used.
            </p>
          </div>
        </div>
      )}

      <div className="flex flex-wrap items-center gap-3">
        {running ? (
          <button type="button" className="btn btn-ghost" onClick={onCancel}>■ Stop stream</button>
        ) : (
          <button type="button" className="btn btn-primary" onClick={onRun} disabled={blank || llmBlocked}>
            🔍 Run Dark-Pattern Audit
          </button>
        )}
        <label className="flex cursor-pointer items-center gap-2 text-xs text-slate-500">
          <input
            type="checkbox"
            className="h-4 w-4 accent-indigo-600"
            checked={Boolean(forceRerun)}
            onChange={(e) => onForceRerun(e.target.checked)}
            disabled={running}
          />
          Force re-run (ignore the saved result for this exact input)
        </label>
        {llmBlocked && (
          <span className="text-xs text-amber-600 dark:text-amber-400" role="alert">
            {engine === "llm" && !hasServerKey
              ? "The server has no Gemini key configured; choose the Python engine or ask the operator to set one."
              : "Gemini AI is disabled server-side. Use the Python engine or enable Gemini in Settings."}
          </span>
        )}
        {running && <span className="text-xs text-slate-500">Running the audit — live progress below.</span>}
      </div>
    </section>
  );
}
