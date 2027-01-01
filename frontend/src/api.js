// Thin API client.
// - The Gemini API key lives ONLY in the backend environment; this client never sees or sends it.
// - The JWT access token is kept in memory + localStorage ("subtrap-token") for persistent sessions.
const BASE = import.meta.env.VITE_API_BASE || "";
const TOKEN_KEY = "subtrap-token";

export class ApiError extends Error {
  constructor(message, status, extra = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.kind = extra.kind; // e.g. "unavailable" | "auth" | "request" | "timeout"
    this.retryable = extra.retryable;
  }
}

export const getToken = () => {
  try {
    return localStorage.getItem(TOKEN_KEY) || "";
  } catch {
    return "";
  }
};

export const setToken = (token) => {
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token);
    else localStorage.removeItem(TOKEN_KEY);
  } catch {
    /* storage unavailable */
  }
};

function authHeaders(token) {
  return token ? { Authorization: `Bearer ${token}` } : {};
}

async function request(path, options = {}, token = getToken()) {
  const res = await fetch(BASE + path, {
    ...options,
    headers: { "Content-Type": "application/json", ...authHeaders(token), ...(options.headers || {}) },
  });
  if (res.status === 401 && path !== "/api/auth/login" && path !== "/api/auth/signup") {
    setToken(""); // expired/invalid session: force re-login
  }
  if (!res.ok) {
    let detail = res.statusText || `HTTP ${res.status}`;
    let extra = {};
    try {
      const body = await res.json();
      if (typeof body.detail === "string") detail = body.detail;
      else if (Array.isArray(body.detail)) detail = body.detail.map((d) => d.msg || JSON.stringify(d)).join("; ");
      extra = { kind: body.kind, retryable: body.retryable };
    } catch {
      /* non-JSON error body */
    }
    throw new ApiError(detail, res.status, extra);
  }
  return res.json();
}

// ------------------------------------------------------------------ auth ---- //

export const signup = (body) =>
  request("/api/auth/signup", { method: "POST", body: JSON.stringify(body) }, "").then((r) => {
    setToken(r.access_token);
    return r;
  });

export const login = (body) =>
  request("/api/auth/login", { method: "POST", body: JSON.stringify(body) }, "").then((r) => {
    setToken(r.access_token);
    return r;
  });

export const logout = () =>
  request("/api/auth/logout", { method: "POST" }).finally(() => setToken(""));

export const getMe = () => request("/api/auth/me");

// --------------------------------------------------------------- config ----- //

export const getConfig = () => request("/api/config");

export const setGeminiEnabled = (enabled) =>
  request("/api/settings/gemini", { method: "POST", body: JSON.stringify({ enabled }) });

// --------------------------------------------------------------- audits ---- //

export const listAudits = (limit = 10, offset = 0) =>
  request(`/api/audits?limit=${limit}&offset=${offset}`);

export const getAuditDetail = (threadId) => request(`/api/audits/${threadId}`);

export const getAudit = (threadId) => request(`/api/audit/${threadId}`);

export const approveAudit = (threadId, body) =>
  request(`/api/audit/${threadId}/approve`, { method: "POST", body: JSON.stringify(body) });

/**
 * POST /api/audit/stream and consume Server-Sent Events with fetch + ReadableStream.
 * A watchdog aborts the request if no bytes arrive for `idleTimeoutMs`, so a stalled
 * connection can never hang the UI silently.
 */
export async function streamAudit({ text, engine, model, forceRerun, signal, onEvent, idleTimeoutMs = 45000 }) {
  const controller = new AbortController();
  let idleTimedOut = false;
  let timer;
  const arm = () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      idleTimedOut = true;
      controller.abort();
    }, idleTimeoutMs);
  };
  const forwardAbort = () => controller.abort();
  if (signal) {
    if (signal.aborted) controller.abort();
    else signal.addEventListener("abort", forwardAbort, { once: true });
  }

  try {
    arm();
    const res = await fetch(`${BASE}/api/audit/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream", ...authHeaders(getToken()) },
      body: JSON.stringify({ text, engine: engine || null, model: model || null, force_rerun: Boolean(forceRerun) }),
      signal: controller.signal,
    });
    if (!res.ok || !res.body) {
      let detail = res.statusText;
      try {
        const body = await res.json();
        if (typeof body.detail === "string") detail = body.detail;
        else if (Array.isArray(body.detail)) detail = body.detail.map((d) => d.msg || JSON.stringify(d)).join("; ");
      } catch {
        /* ignore */
      }
      throw new ApiError(detail || "Failed to start audit", res.status);
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      arm();
      buffer = (buffer + decoder.decode(value, { stream: true })).replace(/\r\n/g, "\n");
      let sep;
      while ((sep = buffer.indexOf("\n\n")) !== -1) {
        const frame = buffer.slice(0, sep);
        buffer = buffer.slice(sep + 2);
        const evt = parseFrame(frame);
        if (evt) onEvent(evt);
      }
    }
  } catch (e) {
    if (idleTimedOut) {
      throw new ApiError(`No data received from the server for ${Math.round(idleTimeoutMs / 1000)}s - the connection stalled.`, 0);
    }
    throw e;
  } finally {
    clearTimeout(timer);
    if (signal) signal.removeEventListener("abort", forwardAbort);
  }
}

/** Parse one SSE frame ("event: x\ndata: {...}") into {event, data}. */
function parseFrame(frame) {
  let event = "message";
  const data = [];
  for (const line of frame.split("\n")) {
    if (!line || line.startsWith(":")) continue; // keep-alive comment
    const idx = line.indexOf(":");
    const field = idx === -1 ? line : line.slice(0, idx);
    const value = idx === -1 ? "" : line.slice(idx + 1).replace(/^ /, "");
    if (field === "event") event = value;
    else if (field === "data") data.push(value);
  }
  if (!data.length) return null;
  try {
    return { event, data: JSON.parse(data.join("\n")) };
  } catch {
    return null;
  }
}

/**
 * WebSocket progress feed for one audit thread.
 * - Authenticated with the JWT (query param: browsers cannot set WS headers).
 * - Reconnects with capped backoff while `shouldRetry()` stays true.
 * - Silently ends on {"type":"closed"} / {"type":"error"} terminal messages.
 */
export function openAuditSocket({ threadId, onMessage, shouldRetry = () => true }) {
  const token = getToken();
  if (!token || !threadId) return { close: () => {} };
  const proto = window.location.protocol === "https:" ? "wss" : "ws";
  const host = BASE ? new URL(BASE).host : window.location.host;
  const url = `${proto}://${host}/api/ws/audits?token=${encodeURIComponent(token)}&thread_id=${encodeURIComponent(threadId)}`;
  let ws = null;
  let closedByUs = false;
  let attempts = 0;
  let retryTimer = null;

  const connect = () => {
    ws = new WebSocket(url);
    ws.onopen = () => {
      attempts = 0;
    };
    ws.onmessage = (e) => {
      try {
        const msg = JSON.parse(e.data);
        onMessage(msg);
        if (msg.type === "closed" || msg.type === "error") {
          closedByUs = true;
          ws.close();
        }
      } catch {
        /* ignore malformed frames */
      }
    };
    ws.onclose = () => {
      if (closedByUs) return;
      if (!shouldRetry()) return;
      attempts += 1;
      const delay = Math.min(15000, 500 * 2 ** Math.min(attempts, 5));
      retryTimer = setTimeout(connect, delay);
    };
  };
  connect();
  return {
    close: () => {
      closedByUs = true;
      clearTimeout(retryTimer);
      if (ws) ws.close();
    },
  };
}
