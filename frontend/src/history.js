// Audit history persisted in this browser's localStorage. Only summaries + the last snapshot are stored;
// API keys are never written here. Entries are safe to delete at any time (the server keeps its own checkpoints).
const LIST_KEY = "subtrap:history:v1";
const SNAP_PREFIX = "subtrap:snapshot:";
export const MAX_HISTORY = 30;

function read(key, fallback) {
  try {
    const raw = localStorage.getItem(key);
    return raw ? JSON.parse(raw) : fallback;
  } catch {
    return fallback;
  }
}

function write(key, value) {
  try {
    localStorage.setItem(key, JSON.stringify(value));
    return true;
  } catch {
    return false; // quota exceeded / storage disabled
  }
}

function drop(key) {
  try {
    localStorage.removeItem(key);
  } catch {
    /* storage unavailable */
  }
}

export function loadHistory() {
  const list = read(LIST_KEY, []);
  return Array.isArray(list) ? list.filter((e) => e && typeof e.thread_id === "string") : [];
}

export function loadSnapshot(threadId) {
  return read(SNAP_PREFIX + threadId, null);
}

/** Title + preview snippet from pasted text or HTML. */
export function deriveMeta(text) {
  const clip = (s, n) => (s.length > n ? `${s.slice(0, n - 1).trimEnd()}…` : s);
  const titleTag = text.match(/<title[^>]*>([\s\S]*?)<\/title>/i);
  const stripped = text
    .replace(/<(script|style)[\s\S]*?<\/\1>/gi, " ")
    .replace(/<[^>]+>/g, " ")
    .replace(/&nbsp;/g, " ");
  const plain = stripped.replace(/\s+/g, " ").trim();
  const firstLine = stripped.split("\n").map((l) => l.replace(/\s+/g, " ").trim()).find(Boolean) || "";
  const title = (titleTag && titleTag[1].replace(/\s+/g, " ").trim()) || firstLine || "Untitled audit";
  return { title: clip(title, 70), snippet: clip(plain, 160) };
}

/**
 * Create or update an entry (undefined patch fields are ignored). Optionally stores the snapshot.
 * Returns the new list, newest first. Evicts the oldest entries on quota errors / over MAX_HISTORY.
 */
export function upsertEntry(patch, snapshot) {
  const now = new Date().toISOString();
  const id = patch.thread_id;
  const clean = Object.fromEntries(Object.entries(patch).filter(([, v]) => v !== undefined));
  let list = loadHistory();
  const idx = list.findIndex((e) => e.thread_id === id);
  if (idx >= 0) {
    list = list.map((e, i) => (i === idx ? { ...e, ...clean, updated_at: now } : e));
  } else {
    list = [{ title: "Untitled audit", snippet: "", created_at: now, ...clean, updated_at: now }, ...list];
  }
  list.slice(MAX_HISTORY).forEach((e) => drop(SNAP_PREFIX + e.thread_id));
  list = list.slice(0, MAX_HISTORY);

  for (let attempt = 0; attempt <= MAX_HISTORY; attempt += 1) {
    const listOk = write(LIST_KEY, list);
    const snapOk = !snapshot || write(SNAP_PREFIX + id, snapshot);
    if (listOk && snapOk) break;
    const victim = [...list.keys()].reverse().find((k) => list[k].thread_id !== id);
    if (victim === undefined) break;
    drop(SNAP_PREFIX + list[victim].thread_id);
    list = list.filter((_, k) => k !== victim);
  }
  return list;
}

export function removeEntry(threadId) {
  const list = loadHistory().filter((e) => e.thread_id !== threadId);
  write(LIST_KEY, list);
  drop(SNAP_PREFIX + threadId);
  return list;
}

export function clearHistory() {
  loadHistory().forEach((e) => drop(SNAP_PREFIX + e.thread_id));
  drop(LIST_KEY);
  return [];
}
