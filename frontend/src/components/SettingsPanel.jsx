import React, { useState } from "react";

/**
 * Settings panel. The Gemini toggle reflects (and changes) the backend runtime configuration;
 * it never exposes or manipulates the API key itself.
 */
export default function SettingsPanel({ config, onToggleGemini, user }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const enabled = Boolean(config?.gemini_enabled);

  const toggle = async () => {
    setBusy(true);
    setError(null);
    try {
      await onToggleGemini(!enabled);
    } catch (e) {
      setError(e.message || "Could not update the Gemini setting.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="space-y-6" aria-labelledby="settings-title">
      <div className="card space-y-4">
        <div>
          <h2 id="settings-title" className="text-lg font-semibold">Settings</h2>
          <p className="text-sm text-slate-500">Server-side AI configuration and account details.</p>
        </div>

        <div className="flex items-center justify-between gap-4 rounded-xl border border-slate-200 p-4 dark:border-slate-800">
          <div className="min-w-0">
            <div className="text-sm font-semibold">Gemini AI assistance</div>
            <p className="mt-0.5 text-xs text-slate-500">
              {enabled
                ? "AI-powered planning, clause investigation, citation repair and notice drafting are enabled."
                : "AI functionality is disabled server-side. Deterministic checks only — audits that need Gemini will be rejected until it is turned back on."}
            </p>
          </div>
          <button
            type="button"
            role="switch"
            aria-checked={enabled}
            aria-label="Gemini AI assistance"
            disabled={busy}
            onClick={toggle}
            className={`relative h-7 w-12 shrink-0 rounded-full transition focus-visible:ring-2 focus-visible:ring-indigo-500 disabled:opacity-50 ${
              enabled ? "bg-emerald-500" : "bg-slate-300 dark:bg-slate-700"
            }`}
          >
            <span className={`absolute top-1 h-5 w-5 rounded-full bg-white transition ${enabled ? "left-6" : "left-1"}`} />
          </button>
        </div>
        <div className="text-xs text-slate-400">
          Status: <span className="font-semibold">{enabled ? "ON" : "OFF"}</span> · the API key stays in the server environment and is never shown here.
        </div>

        {error && (
          <p role="alert" className="rounded-lg bg-red-50 p-3 text-sm text-red-700 dark:bg-red-950/40 dark:text-red-300">{error}</p>
        )}
      </div>

      <div className="card space-y-3">
        <h3 className="text-sm font-semibold uppercase tracking-wide text-slate-500">Runtime details</h3>
        <dl className="grid gap-2 text-sm sm:grid-cols-2">
          <div><dt className="text-xs text-slate-400">Server Gemini key</dt><dd>{config?.has_server_key ? "configured" : "missing"}</dd></div>
          <div><dt className="text-xs text-slate-400">Default model</dt><dd className="font-mono text-xs">{config?.default_model}</dd></div>
          <div><dt className="text-xs text-slate-400">Max citation-repair passes</dt><dd>{config?.max_repair_attempts}</dd></div>
          <div><dt className="text-xs text-slate-400">Per-call timeout</dt><dd>{config?.llm_request_timeout_seconds}s (retries: {config?.llm_max_retries})</dd></div>
          <div><dt className="text-xs text-slate-400">Input budget per AI call</dt><dd>{(config?.input_budget_chars || 0).toLocaleString()} chars</dd></div>
          <div><dt className="text-xs text-slate-400">Notice types</dt><dd className="text-xs">{(config?.action_types || []).join(" · ")}</dd></div>
        </dl>
        <p className="text-xs text-slate-400">
          When the configured model is overloaded the request fails with a retryable error; the app never switches to another model silently.
        </p>
      </div>

      <div className="card space-y-2">
        <h3 className="text-sm font-semibold uppercase tracking-wide text-slate-500">Account</h3>
        <dl className="grid gap-2 text-sm sm:grid-cols-2">
          <div><dt className="text-xs text-slate-400">Username</dt><dd>{user?.username}</dd></div>
          <div><dt className="text-xs text-slate-400">Email</dt><dd>{user?.email}</dd></div>
          <div><dt className="text-xs text-slate-400">Member since</dt><dd>{new Date(user?.created_at || Date.now()).toLocaleDateString()}</dd></div>
        </dl>
      </div>
    </section>
  );
}
