# 🪤 SubTrap Auditor — Autonomous Dark-Pattern & Subscription Trap Detector

An **agentic AI** app that audits Terms of Service, pricing/checkout copy, or raw HTML for dark patterns
(roach-motel cancellation, forced continuity, hidden costs, confirmshaming, pre-checked add-ons, misdirection).

The idea that makes it trustworthy: **every claim the LLM makes must quote the document verbatim, and a
deterministic Python verifier (no LLM) checks that quote.** Hallucinated findings are caught, sent through a
*bounded* repair loop (max 2 passes), and dropped if they can't be substantiated. A human then approves which
findings to act on before the agent drafts a legally grounded notice.

**Stack:** LangGraph (`AsyncSqliteSaver` checkpointer, `interrupt()` / `Command(resume=…)`), Gemini
(`gemini-3.6-flash` by default — **no fallback model**) via `langchain-google-genai`, Pydantic v2,
BeautifulSoup4, RapidFuzz, **FastAPI + SSE + authenticated WebSocket**, **PostgreSQL (SQLAlchemy)** for
users / history / reports / runtime settings, **bcrypt + JWT (PyJWT)** authentication,
**React (Vite) + Tailwind CSS** with a sidebar dashboard, plus the original Streamlit UI (server-side key only).

## What's in the product

- **Accounts**: signup / login / logout / current-user; bcrypt password hashes; HS256 JWTs with expiry;
  protected routes resolve the user from the token only.
- **Audit history** in PostgreSQL: every run persists a row (title, status, friction score, grade, model)
  plus the complete report snapshot as JSONB. The sidebar lists *your* audits with pagination and
  reopens any report; other users' threads are indistinguishable from missing ones.
- **Real-time progress** over an authenticated WebSocket that mirrors actual LangGraph node completions
  (see `docs/API.md` for the message format). SSE remains the transport that drives the stepper.
- **Server-side Gemini only**: the API key never reaches the browser. A Settings toggle turns Gemini
  functionality ON/OFF; when OFF, Gemini-dependent calls fail with a clear `409` instead of degrading.
- **No fallback model**: transient 503/504/429 errors are retried on the configured model only, then the
  run surfaces a retryable error. The application never silently switches models.
- Removed demo/special-case categories ("Sneaky SaaS", "Gym Membership", "Clean Ethical SaaS Policy"):
  they no longer exist as samples or classifications. General subscription-risk detection and the
  six-category dark-pattern taxonomy are unchanged.

## Architecture

```mermaid
flowchart LR
    subgraph Browser["React + Tailwind (Vite)"]
        Auth[AuthPage] --> Shell[Sidebar shell<br/>history · settings · profile]
        Shell --> Input[AuditInput]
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
        Runner["Background audit task<br/>publishes to AuditHub"]
        Router["RoutedLLM<br/>(ContextVar: env key + model)"]
    end
    subgraph Graph["LangGraph (src/graph.py)"]
        G[8-node state machine]
    end
    PG[("PostgreSQL<br/>users · audits · app_settings")]
    CK[("SQLite checkpoints<br/>(kept)")]
    Gemini[["Gemini 3.6 Flash<br/>retries only — no fallback"]]

    SSE --> Runner --> G
    WS --> Runner
    G <--> CK
    G --> Router --> Gemini
    AuthAPI --> PG
    Hist --> PG
    Settings --> PG
    Runner --> PG
    HITL --> Stream --> G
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

Requires **Python 3.11+**, **Node 18+**, and a **PostgreSQL 14+** server.

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# PostgreSQL (adjust names/credentials to your environment)
createdb subtrap
psql -d subtrap -c "CREATE USER subtrap WITH PASSWORD 'subtrap'; GRANT ALL ON DATABASE subtrap TO subtrap;"
psql -d subtrap -f scripts/migrations/001_init.sql     # optional: schema is also created on first startup

cp .env.example .env    # set DATABASE_URL, JWT_SECRET, GEMINI_API_KEY (server-side only)
pytest -q               # offline; runs against temporary SQLite stores with a scripted LLM
```

> Tests never read your real `.env` Gemini key; they inject scripted LLM clients and
> `jwt_secret` explicitly. On Windows, run pytest with `--basetemp` inside the repo if the
> default temp path is not writable.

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

Open <http://localhost:5173>, create an account, paste a policy and run the audit. The URL gains
`?thread=<id>`; refreshing reloads that audit from the checkpoint / persisted snapshot, and the
sidebar keeps the full history across restarts. Production build: `npm run build`, serve
`frontend/dist`, set `VITE_API_BASE` (build time) and `CORS_ORIGINS` (API) if cross-origin.

### Streamlit (original UI)

```bash
streamlit run app.py     # server-side key only; no demo samples ship anymore
```

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `postgresql+psycopg2://subtrap:subtrap@localhost:5432/subtrap` | Users, audit history/reports, runtime settings |
| `JWT_SECRET` | – (**required in production**) | HS256 signing key; ≥ 32 random chars |
| `JWT_EXPIRE_MINUTES` | `60` | Access-token lifetime |
| `GEMINI_API_KEY` | – | Server-side key (accepts `GOOGLE_API_KEY` as an alternate variable) |
| `GEMINI_MODEL` | `gemini-3.6-flash` | Configured model — the only model used |
| `GEMINI_ENABLED` | `true` | Default state of the Gemini toggle; persisted overrides live in `app_settings` |
| `GEMINI_REQUEST_TIMEOUT_SECONDS` | `30` | Per-call Gemini timeout |
| `GEMINI_MAX_RETRIES` | `2` | Retries on transient errors (~1s then ~2s + jitter) — no second model is ever tried |
| `GEMINI_CALL_BUDGET_SECONDS` | `200` | Wall-clock cap per structured call |
| `LLM_DOC_BUDGET_CHARS` | `12000` | Max document characters per Gemini call |
| `AUDIT_TIMEOUT_SECONDS` | `300` | Hard limit per audit run / drafting call |
| `SUBTRAP_DB_PATH` | `subtrap_checkpoints.sqlite` | LangGraph checkpointer (intentionally retained) |
| `CORS_ORIGINS` | `http://localhost:5173,…` | Allowed browser origins |

## API & WebSocket

Full reference with request/response shapes, error codes, the SSE event contract and the WebSocket
message format: **[docs/API.md](docs/API.md)**. Summary:

| Method & path | Purpose |
|---|---|
| `POST /api/auth/signup` · `/api/auth/login` · `/api/auth/logout` · `GET /api/auth/me` | Account lifecycle + JWT issuance |
| `GET /api/config` | Public capabilities incl. `gemini_enabled` (never secrets) |
| `POST /api/settings/gemini` | Authenticated runtime toggle for Gemini functionality |
| `POST /api/audit/stream` | Start an audit; SSE progress + final snapshot (auth required) |
| `GET /api/audits` · `GET /api/audits/{thread_id}` | Paginated history + persisted full reports (owner-scoped) |
| `GET /api/audit/{thread_id}` | Live/checkpointed snapshot for recovery |
| `POST /api/audit/{thread_id}/approve` | Human approval resume / drafting retry |
| `WS /api/ws/audits?token=…&thread_id=…` | Authenticated, owner-scoped live progress (replayed for late joiners) |

## Reliability & security design

1. **Bounded repair loop.** `should_retry_extraction` routes to `citation_repair` only while
   `retry_count < 2`; the repair node re-checks the cap itself, and LangGraph's `recursion_limit`
   (40) is a third guard. A failing repair call degrades to "drop", never aborts the audit.
2. **Clean claim bookkeeping.** State keeps `rejection_log`, `repaired_findings`,
   `dropped_findings` and `rejected_findings`; repaired verified findings carry `repaired: true`,
   all rendered in the *Rejected / repaired claims* drawer.
3. **Resilient Gemini client — single model.** `temperature` / `top_p` / `top_k` are never sent.
   Every call has a 30s timeout plus a hard wall-clock guard. Transient errors (503 / 504 / 429 /
   connection / timeouts) are retried twice with backoff; auth / bad-request errors fail fast; a
   definitive failure trips a per-request circuit breaker. When retries are exhausted the caller
   receives a retryable `unavailable` error mentioning the configured model — **no fallback model**.
4. **Streams can't hang silently.** SSE always ends with `status` or `error`, pings every 10s, and
   the browser aborts after 45s of silence. Audit execution now runs in a background task that
   publishes to an in-process hub: disconnecting the browser **no longer cancels** the run, and both
   SSE and WebSocket subscribers see the identical, real event sequence (with replay for late
   subscribers). Internal exception text is logged server-side only.
5. **Credentials & identity.** The Gemini key lives only in backend env vars / the client closure —
   never in graph state, checkpoints, logs, API responses, or the browser. Passwords are bcrypt
   hashes; JWTs are verified (signature + expiry) on every protected route; ownership checks use the
   authenticated user's id exclusively; SQLAlchemy parameterises all SQL.
6. **Gemini toggle.** Persisted in `app_settings` (seeded from `GEMINI_ENABLED`); disabling returns
   explicit `409`s for audits/drafting while deterministic actions remain available.

## Testing

```bash
pytest -q
```

| File | Covers |
|---|---|
| `tests/test_verifier_and_graph.py` | Quote verification, friction score, HTML signal extraction, graph transitions, HITL pause/resume (fixtures under `tests/fixtures.py`) |
| `tests/test_reliability.py` | Repair cap, repaired / dropped / unresolved bookkeeping, single-model retry/backoff behaviour, no sampling params |
| `tests/test_llm_resilience.py` | 503/504/429 retry + backoff, fail-fast on 400/401/403, hard timeouts, circuit breaker, input budgeting, SSE model metadata, exhaustion surfaces retryable errors with **no fallback** |
| `tests/test_api.py` | SSE flow incl. pause → approve → notice, config contract (no fallback fields), auth-required audit routes, history listing |
| `tests/test_api_reliability.py` | SSE error events, partial-state recovery, retrying a failed draft, repaired/rejected claim snapshots |
| `tests/test_auth_settings_ws.py` | Signup/login/me, bcrypt hash storage, duplicate/weak-input rejection, ownership isolation between users, history persistence across simulated restarts, pagination, Gemini toggle enforcement + restart persistence, missing server key rejection, WebSocket replay/auth/ownership/malformed-thread handling |

All tests run offline with scripted LLM clients and throwaway SQLite stores
(the JSON columns degrade to `sa.JSON` outside PostgreSQL; production uses JSONB).

## Project structure

```
subtrap-auditor/
├── app.py                         # Streamlit dashboard (original UI, env-key only)
├── backend/
│   ├── main.py                    # FastAPI: auth, audits, history, settings, SSE + WS, background runner
│   ├── auth.py                    # bcrypt + JWT (HS256) + get_current_user dependency
│   ├── db.py                      # SQLAlchemy models: users, audits, app_settings (+ engine factory)
│   ├── store.py                   # Audit persistence, history queries, Gemini toggle
│   ├── hub.py                     # In-process pub/sub hub powering SSE + WebSocket
│   ├── llm.py                     # Retry/backoff client for the configured Gemini model only
│   └── schemas.py                 # Pydantic request/response models
├── frontend/                      # Vite + React + Tailwind (auth page, sidebar shell, panels)
├── scripts/migrations/001_init.sql # PostgreSQL DDL (users, audits, app_settings)
├── src/                           # core engine: state, parser, verifier, graph
├── tests/                         # offline engine + API + auth/history/WS tests (fixtures.py)
└── docs/API.md                    # HTTP + WebSocket contract
```

## Limitations

- CSS parsing handles inline styles and simple `.class` / `#id` / `tag` rules only (no cascades, media queries or JS-rendered DOM).
- Fuzzy verification proves a quote *exists*, not that the model interpreted it correctly; the human gate covers that.
- Inputs are capped at 120k characters.
- JWTs are stateless: logout discards the token client-side, and tokens cannot be revoked server-side before expiry (short lifetimes mitigate this).
- The audit store keeps a bounded in-memory hub replay per thread (≤ 128 events / 128 threads); long-past runs are re-read from PostgreSQL/SQLite checkpoints instead.
- The LangGraph checkpointer remains SQLite; migrating it to PostgreSQL is deliberately out of scope here (assessed separately) — audit *results* are already durable in PostgreSQL.
- Drafted notices are AI-generated, not legal advice.
