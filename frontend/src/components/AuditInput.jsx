import React from "react";

/** Input card: text area, sample presets, model + (optional) API key, run/cancel. */
export default function AuditInput({
  text, onTextChange, samples, selectedSample, onSelectSample,
  models, model, onModelChange, apiKey, onApiKeyChange, hasServerKey,
  running, onRun, onCancel, inputBudget = 12000,
}) {
  const needsKey = !hasServerKey && !apiKey.trim();
  const blank = !text.trim();

  return (
    <section className="card space-y-4" aria-labelledby="input-title">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 id="input-title" className="text-lg font-semibold">1 · Paste a policy or checkout page</h2>
        <div className="flex flex-wrap gap-2">
          {samples.map((s) => (
            <button
              key={s.name}
              type="button"
              onClick={() => onSelectSample(s)}
              disabled={running}
              className={`rounded-full border px-3 py-1 text-xs font-medium transition disabled:opacity-50 ${
                selectedSample === s.name
                  ? "border-indigo-500 bg-indigo-50 text-indigo-700 dark:bg-indigo-950 dark:text-indigo-300"
                  : "border-slate-300 text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
              }`}
            >
              {s.kind === "html" ? "</> " : "¶ "}
              {s.name}
            </button>
          ))}
        </div>
      </div>

      <textarea
        className="input h-56 resize-y font-mono text-xs leading-relaxed"
        placeholder="Paste Terms of Service, pricing / checkout text, or raw HTML… or pick a sample above."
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

      <div className="grid gap-3 sm:grid-cols-3">
        <div>
          <label className="label" htmlFor="model">Gemini model</label>
          <select id="model" className="input" value={model} onChange={(e) => onModelChange(e.target.value)} disabled={running}>
            {models.map((m) => (
              <option key={m} value={m}>{m}</option>
            ))}
          </select>
        </div>
        <div className="sm:col-span-2">
          <label className="label" htmlFor="apikey">
            Gemini API key {hasServerKey && <span className="normal-case text-emerald-600 dark:text-emerald-400">(server key detected — optional)</span>}
          </label>
          <input
            id="apikey"
            type="password"
            autoComplete="off"
            className="input"
            placeholder={hasServerKey ? "Leave empty to use the server's key" : "Paste your key (kept in memory only)"}
            value={apiKey}
            onChange={(e) => onApiKeyChange(e.target.value)}
            disabled={running}
          />
        </div>
      </div>

      <div className="flex items-center gap-3">
        {running ? (
          <button type="button" className="btn btn-ghost" onClick={onCancel}>■ Stop</button>
        ) : (
          <button type="button" className="btn btn-primary" onClick={onRun} disabled={blank || needsKey}>
            🔍 Run Dark-Pattern Audit
          </button>
        )}
        {needsKey && !blank && <span className="text-xs text-amber-600 dark:text-amber-400">Add a Gemini API key to run.</span>}
        {running && <span className="text-xs text-slate-500">Streaming live from the LangGraph agent…</span>}
      </div>
    </section>
  );
}
