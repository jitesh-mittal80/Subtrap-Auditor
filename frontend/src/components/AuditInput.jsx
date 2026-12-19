import React, { useRef, useState } from "react";

const MAX_UPLOAD_BYTES = 2 * 1024 * 1024;

function Switch({ checked, onChange, id, label }) {
  return (
    <button
      id={id}
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      onClick={() => onChange(!checked)}
      className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500 ${checked ? "bg-indigo-600" : "bg-slate-300 dark:bg-slate-700"}`}
    >
      <span className={`inline-block h-5 w-5 transform rounded-full bg-white shadow transition ${checked ? "translate-x-5" : "translate-x-0.5"}`} />
    </button>
  );
}

/** Input card: paste or upload text/HTML, pick a model, optionally supply your own API key, run/cancel. */
export default function AuditInput({
  text, onTextChange, models, model, onModelChange,
  useCustomKey, onUseCustomKeyChange, apiKey, onApiKeyChange, hasServerKey,
  running, onRun, onCancel, inputBudget = 12000,
}) {
  const fileRef = useRef(null);
  const [uploadError, setUploadError] = useState(null);
  const blank = !text.trim();
  const keyMissing = useCustomKey ? !apiKey.trim() : !hasServerKey;

  const onFile = async (e) => {
    const file = e.target.files?.[0];
    e.target.value = ""; // allow re-selecting the same file
    if (!file) return;
    setUploadError(null);
    if (file.size > MAX_UPLOAD_BYTES) {
      setUploadError(`“${file.name}” is larger than ${MAX_UPLOAD_BYTES / 1024 / 1024} MB.`);
      return;
    }
    try {
      onTextChange(await file.text());
    } catch {
      setUploadError(`Couldn't read “${file.name}” as text.`);
    }
  };

  return (
    <section className="card space-y-4" aria-labelledby="input-title">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 id="input-title" className="text-lg font-semibold">1 · Paste or upload a policy / checkout page</h2>
        <div className="flex items-center gap-2">
          <input ref={fileRef} type="file" accept=".txt,.text,.md,.html,.htm,text/plain,text/html,text/markdown" className="hidden" onChange={onFile} />
          <button type="button" className="btn btn-ghost !py-1 text-xs" onClick={() => fileRef.current?.click()} disabled={running}>⬆ Upload file</button>
          {text && !running && <button type="button" className="btn btn-ghost !py-1 text-xs" onClick={() => onTextChange("")}>Clear</button>}
        </div>
      </div>

      <textarea
        className="input h-56 resize-y font-mono text-xs leading-relaxed"
        placeholder="Paste Terms of Service, pricing / checkout text, or raw HTML…"
        value={text}
        onChange={(e) => onTextChange(e.target.value)}
        disabled={running}
        spellCheck={false}
        aria-label="Policy text or HTML"
      />
      {uploadError && <p role="alert" className="text-xs text-red-600 dark:text-red-400">{uploadError}</p>}

      {text.length > inputBudget && (
        <p className="rounded-lg bg-slate-100 px-3 py-2 text-xs text-slate-500 dark:bg-slate-800/60 dark:text-slate-400" role="note">
          ⓘ Long input ({text.length.toLocaleString()} characters): deterministic HTML/text checks run on the full text, and Gemini reads it in
          sections of up to {inputBudget.toLocaleString()} characters so each call stays fast.
        </p>
      )}

      <div className="grid gap-4 sm:grid-cols-2">
        <div>
          <label className="label" htmlFor="model">Gemini model</label>
          <select id="model" className="input" value={model} onChange={(e) => onModelChange(e.target.value)} disabled={running}>
            {models.map((m) => (
              <option key={m} value={m}>{m}</option>
            ))}
          </select>
        </div>
        <div>
          <label className="label" htmlFor="custom-key-switch">Custom Gemini API key</label>
          <div className="flex items-center gap-3">
            <Switch id="custom-key-switch" checked={useCustomKey} onChange={onUseCustomKeyChange} label="Use my own Gemini API key" />
            <span className="text-sm font-semibold">{useCustomKey ? "On" : "Off"}</span>
            <span className="text-xs text-slate-500 dark:text-slate-400">{useCustomKey ? "Sent with each request, kept in memory only." : "Using the server's configured key."}</span>
          </div>
        </div>
      </div>

      {useCustomKey && (
        <div>
          <label className="label" htmlFor="apikey">Gemini API key</label>
          <input
            id="apikey"
            type="password"
            autoComplete="off"
            className="input"
            placeholder="Paste your key (session only — never stored)"
            value={apiKey}
            onChange={(e) => onApiKeyChange(e.target.value)}
            disabled={running}
          />
        </div>
      )}

      <div className="flex flex-wrap items-center gap-3">
        {running ? (
          <button type="button" className="btn btn-ghost" onClick={onCancel}>■ Stop</button>
        ) : (
          <button type="button" className="btn btn-primary" onClick={onRun} disabled={blank || keyMissing}>
            🔍 Run Dark-Pattern Audit
          </button>
        )}
        {!blank && keyMissing && !running && (
          <span className="text-xs text-amber-600 dark:text-amber-400">
            {useCustomKey ? "Enter your Gemini API key to run." : "The server has no API key configured — switch “Custom Gemini API key” on and enter yours."}
          </span>
        )}
        {running && <span className="text-xs text-slate-500">Streaming live from the LangGraph agent…</span>}
      </div>
    </section>
  );
}
