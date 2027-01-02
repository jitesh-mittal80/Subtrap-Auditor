# 🪤 SubTrap Auditor — Autonomous Dark-Pattern & Subscription Trap Detector

An **agentic + deterministic** app that audits Terms of Service, pricing/checkout copy, or raw HTML for dark
patterns (roach-motel cancellation, forced continuity, hidden costs, confirmshaming, pre-checked add-ons,
misdirection).

The idea that makes it trustworthy: **every claim — whether produced by Gemini or by the built-in Python
rules — must quote the document verbatim, and a deterministic Python verifier (no LLM) grounds that quote
against the normalized source text.** Shifted or whitespace-mangled citations are snapped to the true source
span by the citation-repair step; anything unrecoverable is flagged ungrounded and dropped before scoring. A
human then approves which findings to act on before a notice is drafted.

**Stack:** LangGraph (`AsyncSqliteSaver` checkpointer, `interrupt()` / `Command(resume=…)`), Gemini
(`gemini-3.6-flash` by default — **no fallback model, and no sampling parameters are ever sent to Gemini 3.x**)
via `langchain-google-genai`, Pydantic v2, BeautifulSoup4, RapidFuzz, **FastAPI + SSE + authenticated
WebSocket**, **PostgreSQL (SQLAlchemy, `psycopg[binary]`)** for users / history / reports / cache / runtime
settings, **bcrypt + JWT (PyJWT)** authentication, **React (Vite) + Tailwind CSS** sidebar dashboard, plus the
original Streamlit UI (server-side key only).

## User-selectable audit engine (`python` vs. `llm`)

Every audit request carries an explicit engine choice — the app never silently substitutes one pipeline for
the other:

- **`python`** — fully deterministic. Rule + DOM-signal findings with exact source spans, deterministic
  verification/repair, aggregation, scoring and grading. Makes **no Gemini calls** and keeps working while the
  Gemini AI toggle is OFF. Notices are assembled from a fixed template that cites the verified quotes.
- **`llm`** — Gemini-assisted extraction (planner + clause investigator + LLM citation repair), with
  deterministic Python aggregation/grading and clearly labeled provenance (`engine`, `model_used`).

Selection surfaces:

- **API**: `POST /api/audit/stream` body `{text, engine: "python" | "llm", model?, force_rerun?}`; the executed
  engine is persisted on every audit record and returned in each snapshot (`engine`), history row, SSE
  terminal event and WebSocket progress feed.
- **UI**: the audit form exposes a labelled engine radio pair ("Python rules (deterministic)" /
  "Gemini LLM assist") plus a "Force re-run" checkbox (see caching below). The Gemini model picker only
  appears for the `llm` engine; when Gemini AI is off (or the server key is missing), `llm` runs are blocked
  with a clear message while `python` runs stay available.

When Gemini AI assistance is disabled, deterministic scoring is unaffected: the `python` engine still produces
findings, Consumer Friction Score and A–F grade end-to-end.

### Product surface around audits

- **Accounts**: signup / login / logout / current-user with bcrypt hashes and JWTs; protected routes resolve
  the user from the verified token only.
- **Audit history** (PostgreSQL): each run persists a row — title, engine, status, friction score, risk grade,
  model, full input text (`audits.input_text`) — plus the complete report snapshot as JSONB. Persistence,
  retrieval and UI state are keyed strictly by `thread_id`, scoped to the owning user; identical or renamed
  titles can never overwrite or swap scores, and other users' threads are indistinguishable from missing ones.
- **Sidebar**: collapsible (ARIA-wired toggle; the collapsed rail keeps New Audit / Auditor / Settings /
  Logout; the preference survives reloads), lists your paginated history, exposes Settings and profile, and
  logs you out. Clicking a history entry reopens that run's report and repopulates the input box with the
  run's exact stored input text; **New Audit** clears the textarea completely so a fresh audit starts empty.

## Runtime diagnostics removed from the UI / API responses

The frontend no longer renders a "Runtime details" panel or any runtime diagnostic widgets — no timings,
retry counters, per-node model chips, raw trace/debug payloads or internal worker metadata. UI-facing audit
serializers carry clean provenance only (`engine`, `model_used`, `cached`); LLM call metadata, retry tallies
and note payloads are not part of the responses. Progress still shows meaningful stage completion messages.

## Architecture

```mermaid
flowchart LR
    subgraph Browser["React + Tailwind (Vite)"]
        Auth[AuthPage] --> Shell[Sidebar shell<br/>history · settings · profile]
        Shell --> Input[AuditInput<br/>engine selector · force re-run]
        Input -->|"POST /api/audit/stream<br/>Authorization: Bearer"| SSE[fetch SSE]
        Input --> WS[/api/ws/audits?token=JWT&thread_id=.../]
        SSE --> Stepper[PipelineStepper]
        WS --> Feed[AuditProgress]
        Stepper --> Dash[FindingsDashboard]
        Dash --> HITL[ApprovalPanel]
    end
    subgraph API["FastAPI (lifespan: AsyncSqliteSaver + SQLAlchemy engine)"]
        AuthAPI["/api/auth/*"]
        Hist["/api/audits · /api/audits/{id}"]
        Settings["/api/settings/gemini"]
        Stream["/api/audit/stream · /api/audit/{id}/approve"]
        Cache["audit_cache lookup<br/>(content-hash replay)"]
        Runner["Background audit task<br/>publishes to AuditHub"]
        Router["RoutedLLM<br/>(ContextVar: env key + model)"]
    end
    subgraph Graph["LangGraph (src/graph.py)"]
        G[engine-routed state machine]
    end
    PG[("PostgreSQL<br/>users · audits · audit_cache · app_settings")]
    CK[("SQLite checkpoints<br/>(kept)")]
    Gemini[["Gemini 3.6 Flash<br/>retries only — no fallback, no sampling kwargs"]]

    SSE --> Cache
    SSE --> Runner --> G
    WS --> Runner
    G <--> CK
    G --> Router --> Gemini
    AuthAPI --> PG
    Hist --> PG
    Settings --> PG
    Cache --> PG
    Runner --> PG
    HITL --> Stream --> G
```

### Engine-routed audit state machine

```mermaid
flowchart TD
    START([START]) --> ingest[ingest_parser<br/>⚙️ deterministic]
    ingest -->|error| END1([END])
    ingest -->|engine = python| det[deterministic_investigator<br/>⚙️ rules + DOM spans]
    ingest -->|engine = llm| planner[audit_planner<br/>🤖 Gemini]
    planner --> investigator[clause_investigator<br/>🤖 Gemini]
    investigator --> verifier[quote_verifier<br/>⚙️ normalize + ground every quote]
    det --> verifier
    verifier -->|rejected quotes AND retry_count &lt; 2| repair[citation_repair<br/>⚙️/🤖 snap or flag ungrounded]
    repair --> verifier
    verifier -->|otherwise| scorer[risk_scorer<br/>⚙️ Friction Score 0-100 + grade A-F]
    scorer --> gate{{human_approval_gate<br/>⏸ interrupt}}
    gate -->|approved| drafter[action_drafter<br/>⚙️ template (python) / 🤖 Gemini (llm)]
    gate -->|declined / nothing verified| END2([END])
    drafter --> END3([END])
```

| Stage | Engine | Responsibility |
|---|---|---|
| `ingest_parser` | Python | HTML vs text detection; cleaning; sections; DOM signals (pre-checked boxes, hidden inputs, `display:none`, tiny / low-contrast text, confirmshaming controls) |
| `audit_planner` / `clause_investigator` | Gemini (`llm` engine only) | 4–6 prioritised checks; structured findings over the taxonomy, chunked for long documents |
| `deterministic_investigator` | Python (`python` engine only) | Rule/regex + DOM-signal findings whose quotes are sliced directly from the cleaned source |
| `quote_verifier` | **Python (both engines)** | Strict enum validation, canonical normalization, exact/fuzzy grounding (≥ 92) with snapping to the true span and a deterministic `start_offset` |
| `citation_repair` | Gemini LLM relocation (`llm` engine) / deterministic snapping (`python` engine) | Runs unconditionally whenever verification rejects a quote: normalizes the citation, repairs fuzzy/offset-shifted quotes, or flags the claim ungrounded and drops it. Capped at 2 passes; a failing repair call degrades to drop, never aborts the audit |
| `risk_scorer` | Python | Weighted, saturating Friction Score + grade from verified findings only |
| `human_approval_gate` | LangGraph | `interrupt()` with verified findings; resumes with selected ids + action type |
| `action_drafter` | Template (`python`) / Gemini (`llm`) | Cancellation/refund email, GDPR/CCPA opt-out, or regulator complaint summary quoting verified text; every selected quote is guaranteed to appear |

## Determinism & content-hash caching

- **Canonical normalization** (`src/verifier.py`): NFKC + quote/dash folding + whitespace collapse (+ casefold
  for hashing) is applied before hashing, chunking and matching, so cosmetic input differences cannot change
  results.
- **Strict enums & stable ordering**: category/severity are validated against the taxonomy; findings are
  deduplicated on `(category, severity, start_offset, normalized_quote)` and sorted deterministically; ids
  follow candidate collection order (`F1`, `F2`, …), keeping approval/repair references stable across runs.
- **Result cache** (`audit_cache` table): keyed by
  `(user_id, sha256(canonical text), engine, ruleset_version, schema_version, model_id)`. Re-running the same
  input with the same engine/model replays the stored pre-approval report (`"cached": true` on the snapshot and
  history row) instead of re-executing; approvals on cached threads draft from the persisted findings.
  Tick **Force re-run (ignore the saved result)** in the UI or send `force_rerun: true` to bypass the cache and
  re-execute the pipeline — the fresh result overwrites the cache entry. Bumping
  `RULESET_VERSION` / `SCHEMA_VERSION` invalidates every stored result.
- **Provenance**: snapshots/history carry `engine`, `model_used` (LLM runs) and `cached` — clean, auditable
  metadata with no Gemini 3.x sampling kwargs involved anywhere. Friction scores, risk grades and every report
  upsert are selected by `thread_id` (unique per run, owner-scoped); `title` is display-only metadata.
- **Full-input persistence**: each audit row stores the complete raw input (`audits.input_text`, migration
  `003_input_text.sql`). `GET /api/audits/{thread_id}` returns it as `input_text` so history selection restores
  the exact run's text; rows created before the migration return `null` and remain fully readable.

## Setup

Requires **Python 3.11+**, **Node 18+**, and a **PostgreSQL 14+** server.

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

PostgreSQL via Docker (container name `subtrap-pg`, driver `psycopg[binary]`):

```bash
docker run -d --name subtrap-pg -p 5432:5432 \
  -e POSTGRES_USER=subtrap -e POSTGRES_PASSWORD=subtrap -e POSTGRES_DB=subtrap postgres:16
```

Apply migrations (optional for fresh databases — the app provisions the schema on startup):

```bash
psql "postgresql://subtrap:subtrap@localhost:5432/subtrap" -f scripts/migrations/001_init.sql
psql "postgresql://subtrap:subtrap@localhost:5432/subtrap" -f scripts/migrations/002_engine_and_cache.sql
psql "postgresql://subtrap:subtrap@localhost:5432/subtrap" -f scripts/migrations/003_input_text.sql
```

Configure and test:

```bash
cp .env.example .env    # set DATABASE_URL, JWT_SECRET, GEMINI_API_KEY (server-side only)
pytest -q               # offline; scripted LLM clients + throwaway SQLite relational stores
```

> Tests never read your real Gemini key. On Windows, if the default temp directory is not writable, run
> `.\.venv\Scripts\python.exe -m pytest --tb=line --basetemp=.pytest_tmp` (the repo ignores `.pytest_tmp/`).

### Backend (FastAPI) — terminal 1

```bash
uvicorn backend.main:app --reload --port 8000      # from the project root
```

### Frontend (React + Vite + Tailwind) — terminal 2

```bash
cd frontend
npm install
npm run dev        # http://localhost:5173 (proxies /api → :8000, incl. the WebSocket)
```

Open <http://localhost:5173>, create an account, pick an engine, paste a policy and run the audit. The URL
gains `?thread=<id>`; refreshing reloads that report from the checkpoint / persisted snapshot, and the sidebar
keeps the full history across restarts. Production build: `npm run build`, serve `frontend/dist`, set
`VITE_API_BASE` (build time) and `CORS_ORIGINS` (API) if cross-origin.

### Streamlit (original UI)

```bash
streamlit run app.py     # server-side key only; no demo samples ship
```

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `postgresql+psycopg://subtrap:subtrap@localhost:5432/subtrap` | Users, audit history/reports, result cache, runtime settings |
| `JWT_SECRET` | – (**required in production**) | HS256 signing key; ≥ 32 random chars |
| `JWT_EXPIRE_MINUTES` | `60` | Access-token lifetime |
| `GEMINI_API_KEY` | – | Server-side key (accepts `GOOGLE_API_KEY` as an alternate variable) |
| `GEMINI_MODEL` | `gemini-3.6-flash` | Configured model — the only model used |
| `GEMINI_ENABLED` | `true` | Default state of the Gemini toggle; persisted overrides live in `app_settings` |
| `GEMINI_REQUEST_TIMEOUT_SECONDS` | `30` | Per-call Gemini timeout |
| `GEMINI_MAX_RETRIES` | `2` | Retries on transient errors — no second model is ever tried |
| `GEMINI_CALL_BUDGET_SECONDS` | `200` | Wall-clock cap per structured call |
| `LLM_DOC_BUDGET_CHARS` | `12000` | Max document characters per Gemini call |
| `AUDIT_TIMEOUT_SECONDS` | `300` | Hard limit per audit run / drafting call |
| `SUBTRAP_DB_PATH` | `subtrap_checkpoints.sqlite` | LangGraph checkpointer (intentionally retained) |
| `CORS_ORIGINS` | `http://localhost:5173,…` | Allowed browser origins |

## API & WebSocket

Full contract with request/response shapes, error codes, the SSE event list and the WebSocket message format:
**[docs/API.md](docs/API.md)**. Summary:

| Method & path | Purpose |
|---|---|
| `POST /api/auth/signup` · `/api/auth/login` · `/api/auth/logout` · `GET /api/auth/me` | Account lifecycle + JWT issuance |
| `GET /api/config` | Public capabilities incl. `gemini_enabled`, selectable `engines`, ruleset/schema versions |
| `POST /api/settings/gemini` | Authenticated runtime toggle for Gemini functionality |
| `POST /api/audit/stream` | Start an audit for the selected engine; SSE progress + final snapshot (auth required) |
| `GET /api/audits` · `GET /api/audits/{thread_id}` | Paginated history + persisted full reports (owner-scoped, engine recorded); the detail response also returns the run's full `input_text` for textarea restoration (`null` on legacy rows) |
| `GET /api/audit/{thread_id}` | Live/checkpointed snapshot for recovery |
| `POST /api/audit/{thread_id}/approve` | Human approval resume / drafting retry (works for cached threads too) |
| `WS /api/ws/audits?token=…&thread_id=…` | Authenticated, owner-scoped live progress (replayed for late joiners) |

## Reliability & security design

1. **Bounded citation repair.** Whenever verification rejects a quote, `citation_repair` runs (both engines):
  it normalizes the citation, snaps fuzzy/offset-shifted quotes to the true contiguous source span, re-submits
  them for verification, and flags anything unrecoverable as ungrounded before dropping it. The router caps
  the loop at 2 passes, the node re-checks the cap defensively, and LangGraph's `recursion_limit` is a third
  guard. A failing repair call degrades to drop rather than aborting.
2. **Clean claim bookkeeping.** State keeps `rejection_log`, `repaired_findings`, `dropped_findings` and
  `rejected_findings`; repaired verified findings carry `repaired: true`. All of it renders in the
  *Rejected / repaired claims* drawer — substance, not runtime counters.
3. **Resilient Gemini client — single model, no sampling kwargs.** `temperature` / `top_p` / `top_k` are never
   sent to Gemini 3.x. Every call has a 30s timeout plus a hard wall-clock guard. Transient errors
   (503 / 504 / 429 / connection / timeouts) are retried twice with backoff; auth / bad-request errors fail
   fast; a definitive failure trips a per-request circuit breaker. Exhausted retries surface as a retryable
   error naming the configured model — **no fallback model**.
4. **Streams can't hang silently.** SSE always ends with `status` or `error`, pings every 10s, and the browser
   aborts after 45s of silence. Audits execute in a background task publishing to an in-process hub; a
   browser disconnect does **not** cancel the run, and both SSE and WebSocket subscribers see the identical,
   real stage sequence (with replay for late subscribers). Internal exception text stays server-side.
5. **Credentials & identity.** The Gemini key lives only in backend env vars / the client closure — never in
   graph state, checkpoints, logs, API responses or the browser. Passwords are bcrypt hashes; JWTs are verified
   (signature + expiry) on every protected route; ownership checks use the authenticated user's id exclusively;
   SQLAlchemy parameterises all SQL. Cache entries are user-scoped and never leak across accounts.
6. **Engine honesty & toggle.** The engine is chosen explicitly per audit and recorded on every row/response.
   Disabling Gemini returns explicit `409`s for LLM audits/drafting while the `python` engine and deterministic
   scoring remain fully available.

## Testing

Full commands, targeted regression invocations and the manual UI smoke checklist live in
**[docs/TESTING.md](docs/TESTING.md)**. Quick start:

```bash
pytest -q
# Windows, restricted temp dir:
.\.venv\Scripts\python.exe -m pytest --tb=line --basetemp=.pytest_tmp
```

| File | Covers |
|---|---|
| `tests/test_verifier_and_graph.py` | Quote grounding/repair snapping, friction score, HTML signal extraction, engine routing, graph transitions, HITL pause/resume (documents in `tests/fixtures.py`) |
| `tests/test_reliability.py` | Repair cap and unconditional execution, repaired / dropped / unresolved bookkeeping, single-model retry/backoff, no sampling params |
| `tests/test_llm_resilience.py` | 503/504/429 retry + backoff, fail-fast on 400/401/403, hard timeouts, circuit breaker, input budgeting, provenance-only SSE payloads (no runtime debug fields), exhaustion surfaces retryable errors with **no fallback** |
| `tests/test_api.py` | SSE flow incl. pause → approve → notice, config contract (engines present; no fallback fields), auth-required audit routes, history listing |
| `tests/test_api_reliability.py` | SSE error events, partial-state recovery, retrying a failed draft, repaired/rejected claim snapshots incl. `retry_count` bookkeeping |
| `tests/test_auth_settings_ws.py` | Signup/login/me, bcrypt hash storage, duplicate/weak-input rejection, ownership isolation, history persistence across simulated restarts, pagination, Gemini toggle enforcement + restart persistence, missing server key rejection, WebSocket replay/auth/ownership/malformed-thread handling |
| `tests/test_regression_engine_scoring.py` | Deterministic `python` scoring variation (clean Northstar/Amazon/transparent fixtures score 0/A; trap-heavy ≥ 60 across categories; mixed in between), cache-key isolation (text/engine/model/user + `force_rerun` bypass), engine-accurate node badges (rule-based investigator only on `python`; Gemini investigator; **Gemini LLM** citation repair on `llm`), and python-engine citation-repair execution on shifted/unrecoverable quotes |
| `tests/test_regression_history_threads.py` | `thread_id`-keyed friction/risk isolation for two runs sharing one title (approve one, the other stays untouched), direct store upsert targeting only the requested thread row, full input-text persistence/restoration per thread (including cached replays), and legacy rows without `input_text` returning `null` details |
| `tests/test_ui_contract_smoke.py` | UI contract smoke checks: New Audit clears the textarea, history selection restores `input_text`, collapsible sidebar ARIA wiring + persisted state, and engine-accurate stepper labels (rule-based investigator / Gemini investigator / citation repair Gemini LLM vs Python) |

All tests run offline with scripted LLM clients and throwaway SQLite stores (JSON columns degrade to `sa.JSON`
outside PostgreSQL; production uses JSONB).

## Project structure

```
subtrap-auditor/
├── app.py                         # Streamlit dashboard (original UI, env-key only)
├── backend/
│   ├── main.py                    # FastAPI: auth, engines, audits, history, settings, SSE + WS, cache-aware runner
│   ├── auth.py                    # bcrypt + JWT (HS256) + get_current_user dependency
│   ├── db.py                      # SQLAlchemy models: users, audits, audit_cache, app_settings
│   ├── store.py                   # Audit persistence, history queries, cache get/put, Gemini toggle
│   ├── hub.py                     # In-process pub/sub hub powering SSE + WebSocket
│   ├── llm.py                     # Retry/backoff client for the configured Gemini model only
│   └── schemas.py                 # Pydantic request/response models (provenance, no runtime debug)
├── frontend/                      # Vite + React + Tailwind (auth page, sidebar shell, engine selector)
├── scripts/migrations/            # 001_init.sql · 002_engine_and_cache.sql · 003_input_text.sql
├── src/                           # core engine: state, parser, verifier (canonical/repair), graph (engines)
├── tests/                         # offline engine + API + auth/history/WS tests (fixtures.py)
└── docs/API.md                    # HTTP + WebSocket contract
```

## Limitations

- CSS parsing handles inline styles and simple `.class` / `#id` / `tag` rules only (no cascades, media queries or JS-rendered DOM).
- Fuzzy grounding proves a quote exists in the source; the human gate still covers interpretation.
- Inputs are capped at 120k characters.
- JWTs are stateless: logout discards the token client-side; tokens cannot be revoked server-side before expiry (short lifetimes mitigate this).
- The LangGraph checkpointer remains SQLite; migrating it to PostgreSQL is deliberately out of scope here — audit results are already durable in PostgreSQL.
- The Gemini toggle is authenticated but not role-restricted (single-tenant assumption).
- Drafted notices are AI-generated or deterministically assembled and are not legal advice.
