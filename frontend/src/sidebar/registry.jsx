import HistoryPanel from "./HistoryPanel.jsx";

/**
 * Sidebar section registry. The Sidebar renders nav + content purely from this array, so adding a
 * section (Settings, Rules, Exports, ...) means appending an entry here — no layout changes:
 *
 *   { id: "settings", label: "Settings", icon: "⚙️", component: SettingsPanel, badge: (ctx) => 0 }
 *
 * - `component` receives `{ ctx }`, the shared context object built in App.jsx.
 * - `badge(ctx)` (optional) returns a number shown next to the nav item when > 0.
 */
export const SIDEBAR_SECTIONS = [
  { id: "history", label: "History", icon: "🕘", component: HistoryPanel, badge: (ctx) => ctx.history.length },
];
