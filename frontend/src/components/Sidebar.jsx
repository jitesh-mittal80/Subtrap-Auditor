import React from "react";

const STATUS_STYLE = {
  running: "bg-sky-100 text-sky-700 dark:bg-sky-950 dark:text-sky-300",
  paused_for_approval: "bg-amber-100 text-amber-700 dark:bg-amber-950 dark:text-amber-300",
  completed: "bg-emerald-100 text-emerald-700 dark:bg-emerald-950 dark:text-emerald-300",
  error: "bg-red-100 text-red-700 dark:bg-red-950 dark:text-red-300",
};
const STATUS_LABEL = {
  running: "Running",
  paused_for_approval: "Awaiting approval",
  completed: "Completed",
  error: "Failed",
};
const GRADE_STYLE = {
  A: "bg-emerald-100 text-emerald-700 dark:bg-emerald-950 dark:text-emerald-300",
  B: "bg-lime-100 text-lime-700 dark:bg-lime-950 dark:text-lime-300",
  C: "bg-amber-100 text-amber-700 dark:bg-amber-950 dark:text-amber-300",
  D: "bg-orange-100 text-orange-700 dark:bg-orange-950 dark:text-orange-300",
  F: "bg-red-100 text-red-700 dark:bg-red-950 dark:text-red-300",
};

function fmtDate(iso) {
  try {
    return new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
  } catch {
    return iso || "";
  }
}

/** Persistent, collapsible app sidebar: identity, new audit, history, settings, profile, logout. */
export default function Sidebar({
  user, view, onView, onNewAudit, history, onRefreshHistory, onOpenAudit, onLogout,
  activeThread, geminiEnabled, dark, onToggleDark, collapsed = false, onToggleCollapsed,
}) {
  const { items = [], total = 0, loading, error } = history;
  const canLoadMore = items.length < total;

  if (collapsed) {
    return (
      <aside id="app-sidebar" className="flex h-full w-14 shrink-0 flex-col items-center gap-3 border-r border-slate-200 bg-white py-4 dark:border-slate-800 dark:bg-slate-900">
        <span className="text-2xl" aria-hidden>🪤</span>
        <button type="button" className="btn btn-primary !px-2" onClick={onNewAudit} title="New audit" aria-label="New audit">＋</button>
        <button type="button" className={`btn !px-2 ${view === "audit" ? "btn-primary" : "btn-ghost"}`} onClick={() => onView("audit")} title="Auditor" aria-label="Open auditor" aria-current={view === "audit" ? "page" : undefined}>🧭</button>
        <button type="button" className={`btn !px-2 ${view === "settings" ? "btn-primary" : "btn-ghost"}`} onClick={() => onView("settings")} title="Settings" aria-label="Open settings" aria-current={view === "settings" ? "page" : undefined}>⚙️</button>
        <button type="button" className="btn btn-ghost !px-2" onClick={onLogout} title="Logout" aria-label="Log out">⏻</button>
        <div className="mt-auto flex flex-col items-center gap-2">
          <span className={`h-2 w-2 rounded-full ${geminiEnabled ? "bg-emerald-500" : "bg-slate-400"}`} title={`Gemini AI is ${geminiEnabled ? "ON" : "OFF"} (server setting)`} aria-hidden />
          <button type="button" className="btn btn-ghost !px-2" onClick={onToggleDark} title="Toggle theme" aria-label="Toggle dark mode">{dark ? "☀️" : "🌙"}</button>
          <button
            type="button"
            className="btn btn-ghost !px-2"
            onClick={onToggleCollapsed}
            aria-label="Expand sidebar"
            aria-expanded={false}
            aria-controls="app-sidebar"
            title="Expand sidebar"
          >
            »
          </button>
        </div>
      </aside>
    );
  }

  return (
    <aside id="app-sidebar" className="flex h-full w-full flex-col gap-4 border-r border-slate-200 bg-white px-4 py-4 dark:border-slate-800 dark:bg-slate-900 lg:w-72">
      <div className="flex items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-3">
          <span className="text-2xl" aria-hidden>🪤</span>
          <div className="min-w-0">
            <div className="truncate text-base font-extrabold leading-tight">SubTrap Auditor</div>
            <div className="truncate text-xs text-slate-500">Subscription trap auditing</div>
          </div>
        </div>
        <button
          type="button"
          className="btn btn-ghost !px-2 !py-1 text-xs"
          onClick={onToggleCollapsed}
          aria-label="Collapse sidebar"
          aria-expanded
          aria-controls="app-sidebar"
          title="Collapse sidebar"
        >
          «
        </button>
      </div>

      <button
        type="button"
        className={`btn w-full ${view === "audit" ? "btn-primary" : "btn-ghost"}`}
        onClick={() => (view === "audit" ? onNewAudit() : onView("audit"))}
      >
        ＋ New audit
      </button>

      <nav className="flex gap-2" aria-label="Sections">
        <button
          type="button"
          className={`btn flex-1 ${view === "audit" ? "btn-primary" : "btn-ghost"}`}
          onClick={() => onView("audit")}
          aria-current={view === "audit" ? "page" : undefined}
        >
          Auditor
        </button>
        <button
          type="button"
          className={`btn flex-1 ${view === "settings" ? "btn-primary" : "btn-ghost"}`}
          onClick={() => onView("settings")}
          aria-current={view === "settings" ? "page" : undefined}
        >
          Settings
        </button>
      </nav>

      <section className="flex min-h-0 flex-1 flex-col" aria-labelledby="history-title">
        <div className="mb-1 flex items-center justify-between">
          <h2 id="history-title" className="text-xs font-semibold uppercase tracking-wide text-slate-500">History</h2>
          <button type="button" onClick={onRefreshHistory} disabled={loading}
                  className="rounded px-1 text-xs text-slate-400 hover:text-slate-600 disabled:opacity-50" title="Refresh history">
            ↻
          </button>
        </div>

        <div className="min-h-0 flex-1 space-y-2 overflow-y-auto pr-1" role="list">
          {loading && items.length === 0 && (
            <div className="space-y-2" aria-hidden>
              {[0, 1, 2].map((i) => (
                <div key={i} className="h-16 animate-pulse rounded-xl bg-slate-100 dark:bg-slate-800/60" />
              ))}
            </div>
          )}

          {!loading && error && (
            <div role="alert" className="rounded-lg bg-red-50 p-3 text-xs text-red-700 dark:bg-red-950/40 dark:text-red-300">
              <div className="font-semibold">Couldn’t load history</div>
              <div className="mt-1 break-words">{error}</div>
              <button type="button" className="btn btn-ghost mt-2 !px-2 !py-1 text-xs" onClick={onRefreshHistory}>Retry</button>
            </div>
          )}

          {!loading && !error && items.length === 0 && (
            <div className="rounded-xl border border-dashed border-slate-300 p-4 text-center text-xs text-slate-500 dark:border-slate-700">
              No audits yet. Run your first audit to see it here.
            </div>
          )}

          {items.map((h) => (
            <button
              key={h.thread_id}
              type="button"
              role="listitem"
              onClick={() => onOpenAudit(h.thread_id)}
              className={`w-full rounded-xl border p-3 text-left transition hover:bg-slate-50 dark:hover:bg-slate-800/60 ${
                activeThread === h.thread_id
                  ? "border-indigo-500 bg-indigo-50 dark:bg-indigo-950/40"
                  : "border-slate-200 dark:border-slate-800"
              }`}
            >
              <div className="truncate text-sm font-semibold" title={h.title}>{h.title}</div>
              <div className="mt-1 flex flex-wrap items-center gap-1.5">
                <span className={`rounded-full px-2 py-0.5 text-[10px] font-bold ${STATUS_STYLE[h.status] || STATUS_STYLE.running}`}>
                  {STATUS_LABEL[h.status] || h.status}
                </span>
                <span className={`rounded-full px-2 py-0.5 text-[10px] font-bold ${h.engine === "python" ? "bg-sky-100 text-sky-700 dark:bg-sky-950 dark:text-sky-300" : "bg-violet-100 text-violet-700 dark:bg-violet-950 dark:text-violet-300"}`}>
                  {h.engine === "python" ? "Python" : "Gemini"}
                </span>
                {h.risk_grade && (
                  <span className={`rounded-full px-2 py-0.5 text-[10px] font-bold ${GRADE_STYLE[h.risk_grade] || GRADE_STYLE.C}`}>
                    {h.risk_grade}
                  </span>
                )}
                {h.friction_score != null && (
                  <span className="text-[10px] font-semibold text-slate-500">score {h.friction_score}</span>
                )}
              </div>
              <div className="mt-1 truncate text-[11px] text-slate-400">{fmtDate(h.created_at)}</div>
            </button>
          ))}
        </div>

        {canLoadMore && (
          <button type="button" className="btn btn-ghost mt-2 w-full !py-1.5 text-xs" onClick={history.onLoadMore} disabled={loading}>
            {loading ? "Loading…" : `Load more (${items.length}/${total})`}
          </button>
        )}
      </section>

      <div className="space-y-3 border-t border-slate-200 pt-3 dark:border-slate-800">
        <div className="flex items-center gap-2 text-xs">
          <span className={`h-2 w-2 rounded-full ${geminiEnabled ? "bg-emerald-500" : "bg-slate-400"}`} aria-hidden />
          <span className="text-slate-500">Gemini AI is {geminiEnabled ? "ON" : "OFF"} (server setting)</span>
        </div>
        <div className="flex items-center justify-between gap-2">
          <div className="min-w-0">
            <div className="truncate text-sm font-semibold">{user?.username || "—"}</div>
            <div className="truncate text-[11px] text-slate-400">{user?.email || ""}</div>
          </div>
          <button type="button" className="btn btn-ghost !px-2 !py-1 text-xs" onClick={onLogout}>Logout</button>
        </div>
        <button type="button" className="btn btn-ghost w-full !py-1.5 text-xs" onClick={onToggleDark} aria-label="Toggle dark mode">
          {dark ? "☀️ Light theme" : "🌙 Dark theme"}
        </button>
      </div>
    </aside>
  );
}
