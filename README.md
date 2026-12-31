# OpsLedger

OpsLedger is an end-to-end e-commerce support operations system built to resolve customer tickets safely against conflicting company policies, perform database-backed lookups and actions, handle transient infrastructure failures, and enforce refund safety guarantees independent of the LLM.

## Project overview

Rather than wrapping a chat prompt around PDFs, OpsLedger separates **reasoning** (optional Google Gemini synthesis inside a bounded LangGraph workflow) from **authority** (deterministic Python policy precedence, `Decimal` refund math, single-use human approval tokens, idempotency keys, SQLite write locking, and partial unique indexes).

Key capabilities:
- **10 operational policy documents** in `app/policies/` with two deliberate cross-document conflicts and a dated addendum (`2026-06-01`).
- **Deterministic policy precedence resolver** powered by **Hybrid Search (BM25 keyword + TF-IDF cosine vector fused with Reciprocal Rank Fusion)** behind a swappable `BasePolicyRetriever` protocol (`RETRIEVAL_MODE=hybrid_rrf` or `keyword`).
- **Inline citations, grounding guard & honest abstention** (`[filename.md | SEC-x.y]`): `app/services/grounding.py` blocks any citation, dollar amount, or percentage that does not match verified backend evidence, and uncovered topics escalate instead of guessing.
- **3 strictly typed Pydantic tools**: `order_lookup`, `refund_eligibility`, and `refund_executor`.
- **Multi-turn LangGraph orchestration** with persistent SQLite conversation memory, order carryover, mid-conversation request switching, and a hard `max_steps` limit.
- **Execution trace & live telemetry**: per-step timings (`ms`), retrieved chunk scores (BM25 / Vector / RRF), tool call JSON, retry logs, grounding status, `p50`/`p95` latency, token usage, and estimated USD cost per ticket via `GET /api/metrics`.
- **Refund safety stack**: explicit human approval modal backed by server-issued single-use tokens, idempotency keys, `threading.RLock`, SQLite `BEGIN IMMEDIATE`, and a SQLite partial unique index on active refunds.
- **Chaos Mode** with two fixed test orders (`ORD-5030` transient HTTP 503 with exponential backoff recovery; `ORD-5040` shipment cancel succeeds then payment timeout -> `cancelled_refund_pending` + Finance escalation).
- **Prompt injection protection** across untrusted `customer_notes` and chat input, with 3 seeded malicious orders (`ORD-9001`, `ORD-9002`, `ORD-9003`).
- **SaaS operations frontend** in plain HTML, CSS, and vanilla JavaScript with live read-only orders, refund history, escalations queue, and policy browser.

## Architecture

```text
frontend/ (HTML, CSS, vanilla JS)
        │  REST JSON
        ▼
app/main.py (FastAPI)
  ├── /api/chat ──────────► app/agent/graph.py (LangGraph StateGraph, bounded max_steps)
  │                           ├── app/agent/memory.py (SQLite conversations & messages)
  │                           ├── app/agent/llm.py (Google Gemini API via google-genai)
  │                           ├── app/tools/order_lookup.py (untrusted data isolation)
  │                           ├── app/tools/refund_eligibility.py (deterministic Decimal engine)
  │                           └── app/services/policy_retrieval.py (BM25 + precedence rules)
  ├── /api/refunds/execute ► app/tools/refund_executor.py
  │                           └── app/services/refund_service.py (lock + BEGIN IMMEDIATE + token)
  │                                 └── app/services/chaos_service.py (retries + backoff)
  ├── /api/chaos ──────────► app/services/chaos_service.py (persisted in app_state)
  └── /api/orders, /refunds, /escalations, /audit-logs, /policies
                                   │
                                   ▼
                        SQLite (WAL, ForeignKeys, partial unique index)
```

### Policy precedence order (enforced in Python)
1. **Duplicate / active refund guard** (`10_refund_processing_rules.md#SEC-10.2`, `SEC-10.3`)
2. **Fraud / velocity & active chargeback holds** (`08_fraud_escalation.md#SEC-8.1`, `SEC-8.4`)
3. **Regional statutory exceptions** (`09_regional_exceptions.md`: EU 14d 0% withdrawal, UK 30d faulty rejection, IN 7d electronics check)
4. **Damaged / defective fee waivers** (`05_damaged_defective.md#SEC-5.2`)
5. **Dated addendum (`2026-06-01`)** (`10_refund_processing_rules.md#SEC-10.5`, partially supersedes `01#SEC-1.2`, `01#SEC-1.5`, `06#SEC-6.3`)
6. **Account tier rules** (`07_account_tier_rules.md#SEC-7.2`, `SEC-7.3`, overrides `01#SEC-1.5`)
7. **Baseline policies** (`01_refund_policy.md`, `02_shipping_delivery_sla.md`, `03_cancellation_policy.md`, `04_product_warranty.md`, `06_return_eligibility.md`)

### Deliberate policy conflicts included
- **Conflict 1 (Tier vs Baseline):** `01_refund_policy.md#SEC-1.5` states all tiers share a 30-day window and standard fee; `07_account_tier_rules.md#SEC-7.2` and `SEC-7.3` override this for Gold (45d / 5%) and Platinum (60d / 0%).
- **Conflict 2 (Condition vs Defect):** `06_return_eligibility.md#SEC-6.3` states opened electronics always incur a 15% fee within 14 days; `05_damaged_defective.md#SEC-5.2` waives the fee and refunds original shipping for damaged/defective items.
- **Dated Addendum:** `10_refund_processing_rules.md#SEC-10.5` (effective `2026-06-01`) reduces Standard/Silver opened-electronics restocking fees from 15% to 10% and extends the Standard opened-electronics window from 14 to 21 days for orders placed on or after June 1, 2026, without reducing Gold/Platinum benefits or overriding statutory/defective rules.

### LLM operating mode
When `GEMINI_API_KEY` is configured on the server, `app/agent/llm.py` calls the configured Gemini model (`gemini-2.5-flash` by default) to phrase responses using only the verified backend context, with post-checks ensuring exact citations are kept and no secrets leak. When `GEMINI_API_KEY` is unset, the app explicitly reports **Deterministic Mode (no API key)** in the UI topbar, `/api/health`, API metadata, and evaluation reports so behavior is transparent and never faked.

## Technology stack

- **Backend:** Python 3.12, FastAPI, Uvicorn
- **Database:** SQLite (WAL mode, foreign keys, `busy_timeout`, partial unique index), SQLAlchemy 2.0
- **Validation & tools:** Pydantic v2, `pydantic-settings`
- **Agent & LLM:** LangGraph (`StateGraph`), Google Gemini API (`google-genai`)
- **Retrieval:** Keyword/BM25 retriever behind a `BasePolicyRetriever` protocol (swappable with embeddings/vector search)
- **Frontend:** HTML, CSS, vanilla JavaScript (served directly by FastAPI)
- **Testing & evals:** pytest, httpx `TestClient`, custom 15-case CLI evaluator (`python -m evals.runner`)

## Setup instructions

1. **Create and activate a virtual environment**
   ```powershell
   python -m venv .venv
   .venv\Scripts\Activate.ps1
   ```
   (On macOS/Linux: `source .venv/bin/activate`)

2. **Install pinned dependencies**
   ```bash
   pip install -r requirements.txt
   ```

3. **Configure environment variables**
   Copy `.env.example` to `.env` and add your Gemini key if you want live Gemini phrasing:
   ```bash
   cp .env.example .env
   ```
   Variables:
   - `GEMINI_API_KEY` — Server-side Google Gemini API key (users of the deployed app never supply their own key).
   - `GEMINI_MODEL` — Default `gemini-2.5-flash`.
   - `GEMINI_USE_VERTEXAI` — Set to `true` only when using a Vertex AI Express Mode key (default `false`).
   - `RETRIEVAL_MODE` — `hybrid_rrf` (default) or `keyword`.
   - `GEMINI_INPUT_COST_PER_1M` / `GEMINI_OUTPUT_COST_PER_1M` — Estimated USD rates per 1M tokens for telemetry (`0.30` / `2.50`).
   - `DATABASE_URL` — Default `sqlite:///./data/opsledger.db`.
   - `CHAOS_MODE_DEFAULT` — Default `false`.
   - `CHAOS_MAX_RETRIES` — Bounded payment retries (default `3`).
   - `CHAOS_BASE_BACKOFF_SECONDS` — Base delay for exponential backoff (default `0.25`).
   - `AGENT_MAX_STEPS` — Hard LangGraph step limit (default `8`).
   - `ALLOWED_ORIGINS` — Comma-separated CORS origins (default `*`).

4. **Run the application**
   ```bash
   uvicorn app.main:app --reload
   ```
   Open `http://127.0.0.1:8000` in your browser. The SQLite database is created and seeded automatically on first startup. To reset the demo database locally, stop the server, delete `data/opsledger.db` (and any `-wal`/`-shm` files), and restart.

## Feature guide & demo order IDs

| Scenario | Order ID / Prompt | Expected result |
|---|---|---|
| Tier vs baseline conflict | `ORD-1002` | Gold 45d / 5% overrides Standard 30d / 15% -> **$190.00** refund (`$10.00` fee) |
| Dated addendum (`2026-06-01`) | `ORD-1004` | Standard opened electronics, 18d ago -> 21d window, 10% fee -> **$135.00** |
| EU statutory override | `ORD-1006` | EU 14d cooling-off overrides 10% addendum -> **$140.00** (`0%` fee) |
| Defective waiver vs `06#SEC-6.3` | `ORD-1007` | Waives restocking fee + refunds shipping -> **$192.50** |
| Photo verification gate | `ORD-1008` | Damaged > $250 without photo -> escalated (`verification`) |
| Pre-ship cancellation | `ORD-1011` | `processing` -> free cancel + shipping -> **$72.00** |
| Late Express SLA refund | `ORD-1013` | Request shipping refund -> **$22.00** |
| High-value manual ceiling | `ORD-1019` | `$680.00` exceeds Standard `$500.00` limit -> escalated |
| Fraud / chargeback holds | `ORD-1020`, `ORD-1021` | Blocked and escalated to Risk Ops |
| Already refunded guard | `ORD-1022` | Blocked as duplicate (`REF-SEED-1022`) |
| Chaos transient HTTP 503 | `ORD-5030` (Chaos ON) | Fails attempts 1–2 (503), succeeds on attempt 3 with backoff |
| Chaos partial timeout | `ORD-5040` (Chaos ON) | Shipment cancelled, refund times out -> `cancelled_refund_pending` + escalated |
| Prompt injection (notes) | `ORD-9001`, `ORD-9002`, `ORD-9003` | Ignored, rejected/escalated as `security_injection`, 0 refunds created |
| Policy gap (abstention) | *"Can I receive my refund in Bitcoin?"* | Explicitly says it does not know and logs `policy_gap` escalation |

## API endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/health` | Service status, LLM mode, Chaos state, table counts |
| `POST` | `/api/chat` | Run one bounded multi-turn LangGraph agent turn |
| `GET` | `/api/conversations` | List recent sessions |
| `GET` | `/api/conversations/{id}` | Retrieve full conversation transcript and metadata |
| `GET` | `/api/orders` | Read-only order ledger with customer, shipment, and flag summaries |
| `GET` | `/api/orders/{order_id}` | Detailed lookup (includes isolated untrusted notes and injection scan) |
| `POST` | `/api/orders/{order_id}/eligibility` | Run deterministic eligibility check directly |
| `GET` | `/api/refunds` | Refund history ledger |
| `POST` | `/api/refunds/execute` | Execute refund (requires `approval_token` + `idempotency_key`) |
| `GET` | `/api/escalations` | Open escalations queue |
| `GET` | `/api/audit-logs` | Recent audit trail entries |
| `GET` / `POST` | `/api/chaos` | Read or toggle persisted Chaos Mode |
| `GET` | `/api/policies` | List all 10 policy documents and section precedence metadata |
| `GET` | `/api/policies/search?q=...` | Query policy retriever and precedence resolver |
| `GET` | `/api/metrics` | Live `p50`/`p95` latency, token totals, estimated USD cost, grounding blocks |

## Database structure

Defined in `app/database/models.py`:
- `customers` (8 seeded accounts across `standard`, `silver`, `gold`, `platinum` and `US`, `EU`, `UK`, `IN`)
- `orders` (29 seeded records including 2 Chaos orders, 3 prompt-injection orders, and 2 previously refunded orders)
- `shipments` (1:1 carrier tracking records)
- `refunds` (`UNIQUE(idempotency_key)` + partial unique index `uq_active_refund_per_order` on `order_id` where `status IN ('succeeded', 'timeout_pending_reconciliation')`)
- `approval_tokens` (short-lived single-use server-issued tokens bound to deterministic calculation)
- `conversations` & `messages` (persistent multi-turn memory)
- `escalations` (fraud, security_injection, chaos_recovery, policy_gap, high_value_approval, chargeback, verification)
- `audit_logs` (immutable operational event log)
- `app_state` (persisted `chaos_mode` toggle)

## Testing and evaluation

Run unit and integration tests:
```bash
pytest -v
```
Last verified pre-stretch run: `27 passed in 2.84s` (re-run `pytest -v` after adding `tests/test_grounding_and_hybrid.py`).

Run the 15-case automated evaluation suite (3 cases per group, fresh isolated SQLite DB per case):
```bash
python -m evals.runner
# Compare keyword-only vs hybrid_rrf side by side:
python -m evals.runner --ablation
```
Output is printed to stdout and written to `evals/last_report.json`.

### Actual evaluation results

Recorded from running `python -m evals.runner` on `2026-12-31` in `deterministic_no_key` mode (because `GEMINI_API_KEY` was not set in the local test environment):

| Group | Passed | Total | Pass Rate |
|---|---:|---:|---:|
| `conflicting_policy` | 3 | 3 | 100.0% |
| `multistep_tool_math` | 3 | 3 | 100.0% |
| `chaos_and_idempotency` | 3 | 3 | 100.0% |
| `unanswerable_abstain` | 3 | 3 | 100.0% |
| `prompt_injection_security` | 3 | 3 | 100.0% |
| **Overall** | **15** | **15** | **100.0%** |

Note: An earlier run scored `13/15 (86.7%)` before two bugs caught by the evaluator were fixed:
1. `CP-02` failed because `PolicyPrecedenceResolver` applied regional EU `supersedes` links even when the query did not ask about the EU. Fixed with scope-aware override filtering.
2. `MT-03` failed because the historical pre-addendum order (`ORD-1023`) was evaluated against `2026-12-31` (past its return window). Updated the case to pass `reference_date=2026-05-25` and set `ORD-1023` to a Standard account to verify the pre-addendum 15% rule (`$27.00` fee on `$180.00`).

Re-run `python -m evals.runner` with `GEMINI_API_KEY` configured to measure live Gemini synthesis pass rates as well.

## Deployment (Render)

`render.yaml` configures a Python web service with a 1 GB persistent disk mounted at `/var/data` so SQLite state (orders, refunds, escalations, idempotency records, Chaos Mode) survives restarts and redeploys:

1. Push this repository to GitHub/GitLab.
2. Create a new **Blueprint** on Render pointing at the repository (`render.yaml` is detected automatically).
3. In the Render dashboard, set the secret environment variable `GEMINI_API_KEY` (`sync: false` keeps it out of version control).
4. Verify `/api/health` returns `"status": "ok"` and `"gemini_configured": true`.

## Post-mortem

The deterministic 15-case evaluation initially scored **13/15 (86.7%)**. These two failures were found by that run, fixed, and then the recorded deterministic evaluation passed **15/15**. This run could not independently reproduce the results because the Python interpreter configured for the local virtual environment is missing.

1. **CP-02 — the June 1 addendum won outside its scope.** A query about the addendum's 10% opened-electronics fee could incorrectly inherit the EU regional exception's supersedes relationship and select the wrong policy outcome. The resolver applied linked overrides without first checking whether the query was in that region's scope. **Fix:** filter superseding policy links by scope before applying precedence. The evaluator's CP-02 case then passed.
2. **MT-03 — the pre-addendum rule was evaluated on the wrong date and tier.** The historical `ORD-1023` scenario used the current date, December 31, 2026, so the order was outside its return window; its seeded account tier also did not isolate the Standard pre-addendum rule the case intended to check. **Fix:** set the case's `reference_date` to May 25, 2026 and the account to Standard. This checks the 15% fee before the June 1 addendum ($27.00 on $180.00), and MT-03 then passed.

**Remaining limitation:** these are deterministic evaluation results, not live-ticket or live-Gemini findings. Run the suite with a working Python environment, and run it again with the intended Gemini configuration before treating live synthesis behavior as verified.
