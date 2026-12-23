import React from "react";

/**
 * Input card: text area, model selection and run/cancel.
 * No API-key field: the Gemini key is configured server-side only.
 */
export default function AuditInput({
  text, onTextChange, models, model, onModelChange,
  running, onRun, onCancel, inputBudget = 12000, geminiEnabled = true,
}) {
  const blank = !text.trim();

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
          ⓘ Long input ({text.length.toLocaleString()} characters): deterministic HTML/text checks run on the full text, and Gemini reads it in
          sections of up to {inputBudget.toLocaleString()} characters so each call stays fast.
        </p>
      )}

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

      <div className="flex flex-wrap items-center gap-3">
        {running ? (
          <button type="button" className="btn btn-ghost" onClick={onCancel}>■ Stop stream</button>
        ) : (
          <button type="button" className="btn btn-primary" onClick={onRun} disabled={blank || !geminiEnabled}>
            🔍 Run Dark-Pattern Audit
          </button>
        )}
        {!geminiEnabled && !blank && (
          <span className="text-xs text-amber-600 dark:text-amber-400">
            Gemini AI is disabled server-side. Enable it in Settings to run audits.
          </span>
        )}
        {running && <span className="text-xs text-slate-500">Running the LangGraph agent — live progress below.</span>}
      </div>
    </section>
  );
}
