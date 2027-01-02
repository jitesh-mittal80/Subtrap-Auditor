import React, { useState } from "react";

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

/**
 * Persistent app sidebar: identity, new audit, paginated history, settings, profile, logout.
 * The sidebar is collapsible on all viewports via a toggle button (keyboard accessible).
 * Collapsed state collapses to a slim rail showing only the toggle button.
 */
export default function Sidebar({
  user, view, onView, onNewAudit, history, onRefreshHistory, onOpenAudit, onLogout,
  activeThread, geminiEnabled, dark, onToggleDark,
}) {
  const { items = [], total = 0, loading, error } = history;
  const canLoadMore = items.length < total;

  // Track collapsed state locally — survives audits but resets on full reload.
  const [collapsed, setCollapsed] = useState(false);

  const toggleCollapsed = () => setCollapsed((c) => !c);

  // Collapsed: a slim 48px-wide rail with only the toggle arrow visible.
  if (collapsed) {
    return (
      <aside
        className="relative flex h-full w-12 flex-shrink-0 flex-col items-center border-r border-slate-200 bg-white py-4 dark:border-slate-800 dark:bg-slate-900"
        aria-label="Sidebar (collapsed)"
      >
        <button
          type="button"
          onClick={toggleCollapsed}
          className="rounded-lg p-2 text-slate-400 hover:bg-slate-100 hover:text-slate-600 dark:hover:bg-slate-800 dark:hover:text-slate-300"
          aria-label="Expand sidebar"
          aria-expanded="false"
          aria-controls="sidebar-panel"
        >
          {/* Right-pointing chevron */}
          <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" className="h-5 w-5" aria-hidden="true">
            <path fillRule="evenodd" d="M7.21 14.77a.75.75 0 01.02-1.06L11.168 10 7.23 6.29a.75.75 0 111.04-1.08l4.5 4.25a.75.75 0 010 1.08l-4.5 4.25a.75.75 0 01-1.06-.02z" clipRule="evenodd" />
          </svg>
        </button>

        {/* Active-thread indicator dot */}
        {activeThread && (
          <span className="mt-2 h-2 w-2 rounded-full bg-indigo-500" aria-hidden title="Active audit" />
        )}
      </aside>
    );
  }

  return (
    <aside
      id="sidebar-panel"
      className="flex h-full w-full flex-col gap-4 border-r border-slate-200 bg-white px-4 py-4 dark:border-slate-800 dark:bg-slate-900 lg:w-72"
      aria-label="Sidebar"
    >
      {/* Header row with logo + collapse toggle */}
      <div className="flex items-center gap-3">
        <span className="text-2xl" aria-hidden>🪤</span>
        <div className="min-w-0 flex-1">
          <div className="truncate text-base font-extrabold leading-tight">SubTrap Auditor</div>
          <div className="truncate text-xs text-slate-500">Subscription trap auditing</div>
        </div>
        <button
          type="button"
          onClick={toggleCollapsed}
          className="ml-auto flex-shrink-0 rounded-lg p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-600 dark:hover:bg-slate-800 dark:hover:text-slate-300"
          aria-label="Collapse sidebar"
          aria-expanded="true"
          aria-controls="sidebar-panel"
        >
          {/* Left-pointing chevron */}
          <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" className="h-5 w-5" aria-hidden="true">
            <path fillRule="evenodd" d="M12.79 5.23a.75.75 0 01-.02 1.06L8.832 10l3.938 3.71a.75.75 0 11-1.04 1.08l-4.5-4.25a.75.75 0 010-1.08l4.5-4.25a.75.75 0 011.06.02z" clipRule="evenodd" />
          </svg>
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
              <div className="font-semibold">Couldn't load history</div>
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
