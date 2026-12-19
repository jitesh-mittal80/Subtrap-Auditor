import React, { useState } from "react";
import { SIDEBAR_SECTIONS } from "../sidebar/registry.jsx";

/**
 * Collapsible left navigation. Desktop: sticky column that collapses to an icon rail.
 * Mobile: off-canvas drawer opened from the header. Content is driven by SIDEBAR_SECTIONS.
 */
export default function Sidebar({ collapsed, onToggleCollapsed, mobileOpen, onCloseMobile, ctx }) {
  const [activeId, setActiveId] = useState(SIDEBAR_SECTIONS[0].id);
  const section = SIDEBAR_SECTIONS.find((s) => s.id === activeId) || SIDEBAR_SECTIONS[0];
  const Panel = section.component;
  const hideWhenCollapsed = collapsed ? "md:hidden" : "";

  const select = (id) => {
    setActiveId(id);
    if (collapsed) onToggleCollapsed(); // picking a section from the icon rail expands it
  };

  return (
    <>
      {mobileOpen && <div className="fixed inset-0 z-40 bg-slate-950/50 md:hidden" onClick={onCloseMobile} aria-hidden />}
      <aside
        aria-label="Sidebar"
        className={`fixed left-0 top-0 z-50 flex h-full w-72 flex-col border-r border-slate-200 bg-white transition-transform duration-200 dark:border-slate-800 dark:bg-slate-900
          md:sticky md:top-[57px] md:z-20 md:h-[calc(100vh-57px)] md:translate-x-0 md:shrink-0 md:transition-[width]
          ${mobileOpen ? "translate-x-0" : "-translate-x-full"} ${collapsed ? "md:w-14" : "md:w-72"}`}
      >
        <div className={`flex items-center justify-between border-b border-slate-200 px-3 py-2 dark:border-slate-800 ${collapsed ? "md:justify-center" : ""}`}>
          <span className={`text-xs font-bold uppercase tracking-wide text-slate-400 ${hideWhenCollapsed}`}>Workspace</span>
          <div className="flex items-center gap-1">
            <button type="button" onClick={onToggleCollapsed} className="hidden rounded-md p-1.5 text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800 md:block" aria-label={collapsed ? "Expand sidebar" : "Collapse sidebar"} aria-expanded={!collapsed} title={collapsed ? "Expand sidebar" : "Collapse sidebar"}>
              {collapsed ? "»" : "«"}
            </button>
            <button type="button" onClick={onCloseMobile} className="rounded-md p-1.5 text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800 md:hidden" aria-label="Close sidebar">✕</button>
          </div>
        </div>

        <nav className="flex gap-1 border-b border-slate-200 p-2 dark:border-slate-800 md:flex-col" aria-label="Sections">
          {SIDEBAR_SECTIONS.map((s) => {
            const count = s.badge ? s.badge(ctx) : 0;
            const active = s.id === section.id;
            return (
              <button
                key={s.id}
                type="button"
                onClick={() => select(s.id)}
                aria-current={active ? "page" : undefined}
                title={s.label}
                className={`flex items-center gap-2 rounded-lg px-2.5 py-2 text-sm font-semibold transition ${collapsed ? "md:justify-center" : ""} ${active ? "bg-indigo-50 text-indigo-700 dark:bg-indigo-950/50 dark:text-indigo-300" : "text-slate-600 hover:bg-slate-100 dark:text-slate-300 dark:hover:bg-slate-800"}`}
              >
                <span aria-hidden>{s.icon}</span>
                <span className={`flex-1 text-left ${hideWhenCollapsed}`}>{s.label}</span>
                {count > 0 && <span className={`rounded-full bg-slate-200 px-2 text-xs dark:bg-slate-700 ${hideWhenCollapsed}`}>{count}</span>}
              </button>
            );
          })}
        </nav>

        <div className={`flex-1 overflow-y-auto p-3 ${hideWhenCollapsed}`}>
          <h2 className="mb-2 px-1 text-xs font-bold uppercase tracking-wide text-slate-400">{section.label}</h2>
          <Panel ctx={ctx} />
        </div>
      </aside>
    </>
  );
}
