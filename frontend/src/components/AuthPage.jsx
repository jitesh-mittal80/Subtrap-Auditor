import React, { useState } from "react";
import { ApiError, login, signup } from "../api.js";

/** Full-page login / signup card. The Gemini key is never collected here - it is server-side only. */
export default function AuthPage({ onAuthed }) {
  const [mode, setMode] = useState("login");
  const [username, setUsername] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);

  const submit = async (e) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await (mode === "login"
        ? login({ username, password })
        : signup({ username, email, password }));
      onAuthed();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Request failed. Is the API running?");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="min-h-screen bg-slate-50 px-4 py-10 dark:bg-slate-950">
      <div className="mx-auto max-w-md">
        <div className="mb-6 flex items-center gap-3">
          <span className="text-3xl" aria-hidden>🪤</span>
          <div>
            <h1 className="text-2xl font-extrabold">SubTrap Auditor</h1>
            <p className="text-sm text-slate-500">Autonomous dark-pattern &amp; subscription trap detector</p>
          </div>
        </div>

        <form onSubmit={submit} className="card space-y-4" aria-labelledby="auth-title">
          <div>
            <h2 id="auth-title" className="text-lg font-semibold">
              {mode === "login" ? "Sign in" : "Create your account"}
            </h2>
            <p className="text-sm text-slate-500">
              {mode === "login"
                ? "Access your audit workspace and saved history."
                : "Passwords are stored as bcrypt hashes; sessions use signed JWTs."}
            </p>
          </div>

          <div>
            <label className="label" htmlFor="username">Username {mode === "login" && <span className="normal-case">(or email)</span>}</label>
            <input id="username" className="input" value={username} onChange={(e) => setUsername(e.target.value)}
                   autoComplete="username" required maxLength={80} />
          </div>

          {mode === "signup" && (
            <div>
              <label className="label" htmlFor="email">Email</label>
              <input id="email" type="email" className="input" value={email} onChange={(e) => setEmail(e.target.value)}
                     autoComplete="email" required maxLength={320} />
            </div>
          )}

          <div>
            <label className="label" htmlFor="password">Password</label>
            <input id="password" type="password" className="input" value={password} onChange={(e) => setPassword(e.target.value)}
                   autoComplete={mode === "login" ? "current-password" : "new-password"} required minLength={8} maxLength={128} />
            {mode === "signup" && <p className="mt-1 text-xs text-slate-400">At least 8 characters.</p>}
          </div>

          {error && (
            <p role="alert" className="rounded-lg bg-red-50 p-3 text-sm text-red-700 dark:bg-red-950/40 dark:text-red-300">{error}</p>
          )}

          <button type="submit" className="btn btn-primary w-full" disabled={busy}>
            {busy ? "Working…" : mode === "login" ? "Sign in" : "Create account"}
          </button>

          <button type="button" className="btn btn-ghost w-full" onClick={() => { setMode(mode === "login" ? "signup" : "login"); setError(null); }}>
            {mode === "login" ? "Need an account? Sign up" : "Already registered? Sign in"}
          </button>
        </form>

        <p className="mt-4 text-center text-xs text-slate-400">
          Gemini access is configured on the server; no API key is requested in the browser.
        </p>
      </div>
    </div>
  );
}
