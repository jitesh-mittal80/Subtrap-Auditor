# 🪤 SubTrap Auditor — Autonomous Dark-Pattern & Subscription Trap Detector

An **agentic AI** app that audits Terms of Service, pricing/checkout copy, or raw HTML for dark patterns
(roach-motel cancellation, forced continuity, hidden costs, confirmshaming, pre-checked add-ons, misdirection).

The idea that makes it trustworthy: **every claim the LLM makes must quote the document verbatim, and a
deterministic Python verifier (no LLM) checks that quote.** Hallucinated findings are caught, sent through a
*bounded* repair loop (max 2 passes), and dropped if they can't be substantiated. A human then approves which findings
to act on before the agent drafts a legally grounded notice.

**Stack:** LangGraph (`AsyncSqliteSaver`, `interrupt()` / `Command(resume=…)`), Gemini (`gemini-3.6-flash` by default)
via `langchain-google-genai`, Pydantic v2, BeautifulSoup4, RapidFuzz, **FastAPI + SSE**, **React (Vite) + Tailwind CSS**,
Streamlit (original UI, still works), pytest.

## Screenshots

> Capture these two once the app is running (steps below) and commit them to `docs/screenshots/`.

**1 · Verified findings + DOM evidence** — paste an HTML checkout page with pre-checked add-ons and tiny grey fine print (`tests/html_fixtures.py` has one you can copy); expand the top finding so the
verbatim quote and the DOM chips (pre-checked box, WCAG contrast ratio, tiny font) are visible, with the pipeline stepper above.

![Verified findings with exact quotes and DOM evidence](docs/screenshots/verified-findings.png)

**2 · Human-in-the-loop approval + generated notice** — tick findings in the amber approval panel, choose a notice type,
click *Approve & Generate Notice*, and capture the drafted notice with its Copy / Download buttons.

![Human approval panel and generated notice](docs/screenshots/approval-and-notice.png)

<details><summary>How to capture them</summary>

1. Start both servers (see Setup), open <http://localhost:5173>, paste (or **Upload file**) your own policy / checkout HTML, then **Run Dark-Pattern Audit**.
2. Screenshot 1: after the stream finishes, expand the first finding card (and optionally the *DOM signals* panel).
3. Screenshot 2: select findings → **Approve & Generate Notice**; scroll so the form result and notice are in frame.
4. Save as `docs/screenshots/verified-findings.png` and `docs/screenshots/approval-and-notice.png`.
</details>

## Architecture

### End-to-end flow (React → FastAPI → LangGraph)

```mermaid
flowchart LR
    subgraph Browser["React + Tailwind (Vite)"]
        UI[AuditInput] -->|"POST /api/audit/stream<br/>X-Gemini-Api-Key header"| SSEc[fetch + ReadableStream]
        SSEc --> Stepper[PipelineStepper]
        SSEc --> Dash[FindingsDashboard<br/>verified / rejected / repaired]
        Dash --> HITL[ApprovalPanel]
    end
    subgraph API["FastAPI (lifespan: AsyncSqliteSaver, graph compiled once)"]
        Stream["/api/audit/stream<br/>SSE: thread · node · result · status | error"]
        Get["GET /api/audit/{thread_id}"]
        Approve["POST /api/audit/{thread_id}/approve"]
        Router["RoutedLLM<br/>(ContextVar: key + model)"]
    end
    subgraph Graph["LangGraph (src/graph.py)"]
        G[8-node state machine]
    end
    DB[("SQLite checkpoints<br/>no API keys")]
    Gemini[["Gemini 3.6 Flash<br/>retry on 503/429 → fallback 3.5 Flash-Lite"]]

    SSEc --- Stream --> G
    G <--> DB
    G --> Router --> Gemini
    Stream -.->|"error / dropped connection"| Get
    Get -->|"recover partial state, survive refresh"| Dash
    HITL --> Approve -->|"Command(resume=…)"| G
```

### LangGraph state machine

```mermaid
flowchart TD
    START([START]) --> ingest[ingest_parser<br/>⚙️ deterministic]
    ingest -->|error| END1([END])
    ingest --> planner[audit_planner<br/>🤖 Gemini]
    planner --> investigator[clause_investigator<br/>🤖 Gemini]
    investigator --> verifier[quote_verifier<br/>⚙️ rapidfuzz, no LLM]
    verifier -->|rejected quotes AND retry_count &lt; 2| repair[citation_repair<br/>🤖 Gemini · max 2 passes]
    repair --> verifier
    verifier -->|otherwise| scorer[risk_scorer<br/>⚙️ Friction Score 0-100 + grade A-F]
    scorer --> gate{{human_approval_gate<br/>⏸ interrupt}}
    gate -->|approved| drafter[action_drafter<br/>🤖 Gemini]
    gate -->|declined / nothing verified| END2([END])
    drafter --> END3([END])
```

| Node | Engine | Responsibility |
|---|---|---|
| `ingest_parser` | Python | Detect HTML vs text; clean text; sections; DOM signals (pre-checked boxes, hidden inputs, `display:none`, tiny / low-contrast text via WCAG contrast ratio, confirmshaming buttons) |
| `audit_planner` | Gemini | 4–6 prioritised, document-specific checks (falls back to a canonical checklist if the call fails) |
| `clause_investigator` | Gemini | Structured `Finding`s over the taxonomy, chunked for long documents |
| `quote_verifier` | **Python** | Exact match on normalised text, then `partial_ratio ≥ 92`; splits verified / rejected, snaps fuzzy hits to the true span, flags **repaired** claims |
| `citation_repair` | Gemini | Sees *only* rejected findings: relocates the true quote or drops the finding. **Capped at 2 passes** |
| `risk_scorer` | Python | Weighted, saturating Friction Score + grade |
| `human_approval_gate` | LangGraph | `interrupt()` with verified findings; resumes with selected IDs + action type |
| `action_drafter` | Gemini | Cancellation/refund email, GDPR/CCPA opt-out, or regulator complaint summary quoting verified text |

## Setup

Requires **Python 3.11+** and **Node 18+**.

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                   # add GEMINI_API_KEY (or paste it in the UI)
pytest -q                                              # offline, no API key needed
```

### Backend (FastAPI) — terminal 1

```bash
uvicorn backend.main:app --reload --port 8000          # from the project root
```

### Frontend (React + Vite + Tailwind) — terminal 2

```bash
cd frontend
npm install
npm run dev                                            # http://localhost:5173 (proxies /api → :8000)
```

Open <http://localhost:5173>, paste or upload a policy / checkout page and run the audit. By default the server's
`GEMINI_API_KEY` is used; flip the **Custom Gemini API key** switch **On** to reveal a key field (kept in memory only, sent
as `X-Gemini-Api-Key`, never persisted). Past audits appear in the collapsible **History** sidebar.
The URL gains `?thread=<id>`; refreshing reloads the audit (and any pending approval) from the SQLite checkpoint.
Production build: `npm run build`, serve `frontend/dist`, and set `VITE_API_BASE` (build time) + `CORS_ORIGINS` (API) if cross-origin.

### Streamlit (original UI)

```bash
streamlit run app.py
```

### Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `GEMINI_API_KEY` | – | Server-side key (optional if the UI sends `X-Gemini-Api-Key`) |
| `GEMINI_MODEL` | `gemini-3.6-flash` | Default model |
| `GEMINI_FALLBACK_MODEL` | `gemini-3.5-flash-lite` | Used if the primary exhausts its retries on 503/504/429; empty disables |
| `GEMINI_REQUEST_TIMEOUT_SECONDS` | `30` | Per-call Gemini timeout (stalled calls fail fast → retry / fallback) |
| `GEMINI_MAX_RETRIES` | `2` | Retries per model on transient errors (backoff ~1s, ~2s + jitter) |
| `LLM_DOC_BUDGET_CHARS` | `12000` | Max document characters per Gemini call |
| `AUDIT_TIMEOUT_SECONDS` | `300` | Hard limit per streamed audit / drafting call |
| `SUBTRAP_DB_PATH` | `subtrap_checkpoints.sqlite` | Checkpoint DB (git-ignored) |
| `CORS_ORIGINS` | `http://localhost:5173,…` | Allowed browser origins |

> Model IDs are configurable: if your key doesn't list one of the defaults, set `GEMINI_MODEL` /
> `GEMINI_FALLBACK_MODEL` to IDs from Google AI Studio.

## API

| Method & path | Purpose |
|---|---|
| `GET /api/config` | Server capabilities: key present?, default + fallback model, models, action types, `max_repair_attempts` |
| `POST /api/audit/stream` | Body `{text, model?}`. Streams SSE: `thread`, optional `notice` (long-input budgeting), `node` (per completed node, with `verified`/`rejected`/`repaired`/`retry_count`, and for Gemini nodes `model_used` / `fallback_used` / `retries`), `result` (full snapshot + `llm` usage metadata), then exactly one terminal event: `status` (`paused_for_approval` \| `completed`) **or** `error` (`message`, `kind` = `unavailable` \| `auth` \| `request` \| `timeout` \| …, `retryable`) |
| `GET /api/audit/{thread_id}` | Snapshot (`aget_state`): survives refreshes; used to recover partial state after an error |
| `POST /api/audit/{thread_id}/approve` | Body `{selected_ids, action_type, …}` or `{cancelled: true}`. Resumes with `Command(resume=…)`. If drafting previously failed (`next_nodes == ["action_drafter"]`) the same call **retries** it with the saved approval. `409` not awaiting approval, `422` bad ids, `502` LLM failure, `504` timeout |

## Frontend features

- **Clean input:** paste text/HTML or use **Upload file** (`.txt`, `.md`, `.html`, `.htm`, ≤ 2 MB). There are no built-in presets.
- **Custom API key switch:** Off by default (the field is *unmounted*, nothing is sent and the server's key is used). On reveals the
  key input; switching Off wipes the key from memory. The key is never written to localStorage or to SQLite checkpoints.
- **History sidebar:** collapsible on desktop (icon rail), off-canvas drawer on mobile. Each entry shows a title / snippet,
  timestamp, status, friction score + grade and a `fallback` tag when a fallback model answered. Click to reopen (live state via
  `GET /api/audit/{thread_id}`, or the snapshot saved in this browser if the server no longer has the thread; approvals are
  disabled for offline copies). ✕ deletes one entry, **Clear all** removes everything. History lives in this browser's
  `localStorage` (max 30 entries, summaries + last snapshot; there is no server-side listing because the API has no user accounts).
  Deleting a history entry does not delete the server checkpoint.
- **Extending the sidebar:** append an entry to `SIDEBAR_SECTIONS` in `frontend/src/sidebar/registry.jsx`
  (`{ id, label, icon, component, badge? }`); the sidebar renders navigation and content from that array.

## Reliability design

1. **Bounded repair loop.** `should_retry_extraction` routes to `citation_repair` only while `retry_count < 2`;
   the repair node re-checks the cap itself, and LangGraph's `recursion_limit` (40) is a third guard. A failing repair
   call degrades to "drop", never aborts the audit.
2. **Clean claim bookkeeping.** State keeps `rejection_log` (every failed quote, per pass), `repaired_findings`
   (rejected quote → verified replacement), `dropped_findings` (given up on) and `rejected_findings` (still failing when
   the cap hit). Repaired verified findings carry `repaired: true`. The UI renders all of it in the *Rejected / repaired
   claims* drawer.
3. **Resilient Gemini client** (`backend/llm.py`). Default `gemini-3.6-flash`; `temperature` / `top_p` / `top_k` are
   never sent. Every call has a 30s request timeout plus a hard wall-clock guard, so a stalled call becomes a retryable
   timeout. Transient errors (**503 UNAVAILABLE, 504 DEADLINE_EXCEEDED, 429 RESOURCE_EXHAUSTED**, connection / timeout
   errors) are retried **twice** (~1s then ~2s, +≤25% jitter); if the primary is still failing the same logic runs on
   `gemini-3.5-flash-lite`. Auth / bad-request errors (**400 API_KEY_INVALID, 401, 403**, malformed requests) are never
   retried and fail immediately with a clear message. After a definitive failure a per-request circuit breaker stops
   later nodes from re-spending the retry budget, so outages surface in seconds, not minutes.
   `RoutedLLM` builds this client per request from a `ContextVar`; the key lives only in the client closure.
   Which model answered, `fallback_used` and retry counts are tracked in a per-request `LLMUsage`, streamed via SSE and
   kept in a small in-memory store for `GET /api/audit/{thread_id}`; they are **never written to graph state or checkpoints**.
   When the fallback model rescues a call, the backend logs (once per request) and exposes as metadata (`llm.fallback_message`
   in the `result` / `status` events) exactly: `Rescued via fallback model: gemini-3.5-flash-lite (gemini-3.6-flash was
   overloaded or timed out)` (model names are filled in dynamically). The React UI intentionally does not render it.
   The Streamlit UI keeps using the simpler `src.graph.GeminiClient`.
   **Input budgeting:** DOM / text signal extraction always runs in Python on the full input. The graph already sends Gemini
   sections of ≤12,000 characters; the whole-document citation-repair prompt is reduced to excerpts around the failed
   quotes. A `notice` event (and an inline hint before you run) tells the user when this applies.
4. **Streams can't hang silently.** The SSE generator always ends with `status` or `error` (exceptions, per-run timeout,
   recursion limits), sends `ping` keep-alives every 10s, and the browser aborts if no bytes arrive for 45s.
   Internal exception text is logged server-side, not sent to the browser.
5. **Recovery & visibility.** Fallback rescues are a backend concern (logs + metadata; the History sidebar only carries a
   small `fallback` tag per run). If everything fails, a banner explains why (overloaded / bad key / timeout) with a **Retry audit**
   button that keeps your pasted text; on any stream error or dropped connection the client first calls
   `GET /api/audit/{thread_id}` to keep the partial trace. A refresh mid-run shows an "interrupted" banner; a failed drafting step can be retried without
   re-approving.
6. **Credentials stay out of state.** The key/model travel in a request-scoped `ContextVar`; checkpoints never contain them.

## Testing

```bash
pytest -q
```

| File | Covers |
|---|---|
| `tests/test_verifier_and_graph.py` | Quote verification, friction score, HTML signal extraction, graph transitions, HITL pause/resume |
| `tests/test_reliability.py` | Repair cap, repaired / dropped / unresolved bookkeeping, repair-call failure, Gemini retry/backoff/fallback, no sampling params |
| `tests/test_llm_resilience.py` | 503/504/429 retry + backoff, fallback (+ the backend-only rescue log message), fail-fast on 400/401/403, hard timeouts, circuit breaker, input budgeting, SSE `model_used` / `fallback_used` metadata |
| `tests/test_api.py`, `tests/test_api_reliability.py` | SSE flow, error events, timeout, partial-state recovery, retrying a failed draft |

### Testing the citation-repair loop

Real models rarely hallucinate on cue, so the loop is tested with a **scripted fake LLM**: the "investigator" returns one
real quote plus one invented quote, and the "repair" step returns either the correct passage (→ appears in
`repaired_findings`), a wrong one again (→ loop stops after exactly 2 passes, claim stays in `rejected_findings`), or
raises (→ claim dropped, audit continues). Run just these with:

```bash
pytest tests/test_reliability.py -k "repair" -v
```

To watch it live, run an audit and open **Rejected / repaired claims** in the dashboard; the stepper shows
`↻ n/2 repair loops` whenever Gemini produced a quote the verifier couldn't find.

## Project structure

```
subtrap-auditor/
├── app.py                         # Streamlit dashboard (original UI)
├── backend/                       # FastAPI: main.py (lifespan, SSE, HITL), llm.py (retry/fallback), schemas.py
├── frontend/                      # Vite + React + Tailwind (App, api.js, history.js, components/, sidebar/)
├── src/                           # core engine: state, parser, verifier, graph
├── tests/                         # engine, reliability and API tests (offline); html_fixtures.py = test-only HTML/text fixtures
├── docs/screenshots/              # README images
├── requirements.txt, .env.example, .gitignore
```

## Limitations

- CSS parsing handles inline styles and simple `.class` / `#id` / `tag` rules only (no cascades, media queries or JS-rendered DOM).
- Fuzzy verification proves a quote *exists*, not that the model interpreted it correctly; the human gate covers that.
- Inputs are capped at 120k characters. No user authentication — add it before exposing the API publicly.
- If the browser disconnects mid-audit the server cancels the run; the thread is kept (partial trace) but must be re-run.
- Drafted notices are AI-generated, not legal advice. '
