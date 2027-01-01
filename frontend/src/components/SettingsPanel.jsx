import React, { useState } from "react";

/**
 * Settings panel: the Gemini runtime toggle and account details.
 * Runtime diagnostics (timings, retry counters, model/debug metadata, raw traces) were removed
 * from the UI on purpose; nothing here exposes or manipulates the API key itself.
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
          <p className="text-sm text-slate-500">Audit engine availability and account details.</p>
        </div>

        <div className="grid gap-3 sm:grid-cols-2">
          <div className="rounded-xl border border-slate-200 p-4 dark:border-slate-800">
            <div className="text-sm font-semibold">Python rules engine</div>
            <p className="mt-0.5 text-xs text-slate-500">
              Always available: deterministic findings, verification, scoring and grading with no Gemini calls —
              it also runs while Gemini AI assistance is switched off.
            </p>
          </div>
          <div className="flex items-center justify-between gap-4 rounded-xl border border-slate-200 p-4 dark:border-slate-800">
            <div className="min-w-0">
              <div className="text-sm font-semibold">Gemini AI assistance</div>
              <p className="mt-0.5 text-xs text-slate-500">
                {enabled
                  ? "The LLM-assisted engine is selectable for audits and notice drafting."
                  : "The LLM-assisted engine is disabled server-side. Deterministic audits remain fully available."}
              </p>
              <div className="mt-2 text-xs text-slate-400">
                Status: <span className="font-semibold">{enabled ? "ON" : "OFF"}</span> · the API key stays in the server environment.
              </div>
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
        </div>

        {error && (
          <p role="alert" className="rounded-lg bg-red-50 p-3 text-sm text-red-700 dark:bg-red-950/40 dark:text-red-300">{error}</p>
        )}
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
