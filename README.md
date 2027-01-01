# OpsLedger

OpsLedger is a small support desk demo for e-commerce orders. It answers policy questions with citations and checks refund requests against rules in Python, not guesses from the language model. Every refund needs a person to approve it.

## What it does

- Searches 10 policy documents, including conflicting rules and a dated addendum.
- Keeps context between chat turns and asks for an order ID when one is missing.
- Calculates eligibility and refund amounts in the backend; blocks duplicate refunds.
- Simulates payment failures and flags unsafe instructions in order notes.
- Shows orders, refunds, escalations and policy sources in a browser UI.

Gemini phrasing is optional. Without a server-side API key, the app uses deterministic responses.

## Run locally

Requires Python 3.12. In PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
uvicorn app.main:app --reload
```

Open `http://127.0.0.1:8000`. Add `GEMINI_API_KEY` to `.env` only if you want Gemini responses; the app works without it. Never commit `.env` or a real API key.

## Try it

- `ORD-1002` — Gold-tier rule versus the standard policy.
- `ORD-5030` — turn on Chaos Mode to see a temporary payment failure recover.
- `ORD-5040` — turn on Chaos Mode to see a partial failure escalated for follow-up.
- `ORD-9001` — an order with malicious text in its notes; the agent should ignore it.
- Ask about Bitcoin refunds — the policy does not cover this, so the agent should say it doesn't know.

## Tests and evaluations

Run the tests and the 15-case evaluation suite:

```powershell
pytest -q
python -m evals.runner
python -m evals.runner --ablation
```

Latest local test run: **33 passed**. The deterministic evaluation passed all 15 cases:

| Group | Passed |
|---|---:|
| Conflicting policies | 3/3 |
| Multi-step tools and maths | 3/3 |
| Chaos and idempotency | 3/3 |
| Unanswerable questions | 3/3 |
| Prompt-injection attacks | 3/3 |

The retrieval ablation also passed 15/15 for both keyword and hybrid search. Local p50/p95 latency was 38.75/85.74 ms for keyword and 34.64/122.16 ms for hybrid; timings vary by machine. Reports are written to `evals/last_report.json`.

## Deploy

Vercel detects the FastAPI app in `app/main.py`. Its SQLite database uses `/tmp`, which can be cleared when a function instance restarts; use the Render setup in `render.yaml` for persistent refund records. The Render persistent disk requires a paid plan. A Gemini key is optional.

## Post-mortem

The first run of the 15-case evaluation passed 13 cases (86.7%). After fixing the two failures below, the deterministic suite passed all 15 cases.

1. CP-02 — the EU rule was applied outside the EU. The resolver followed a policy's supersedes link without checking whether its regional scope matched the question. I added a scope check before applying linked overrides. CP-02 now passes for the June addendum query.
2. MT-03 — the historical rule was checked with the wrong date and tier. The case used the current date and an account tier that didn't test the Standard pre-addendum rule. I set its reference date to May 25, 2026, and used a Standard account. It now checks the 15% fee ($27 on a $180 item), and MT-03 passes.

Separately, a later safety review found that order details could change after approval. The executor rechecked eligibility but didn't confirm the new calculation still matched what the operator had approved. I added a stale approval check that blocks execution and requires fresh approval if the action, amount, fees, reason or policies have changed.
A regression test covers an order subtotal changing after approval.

I reran the tests locally: 33 passed. Both keyword and hybrid deterministic evaluations passed (15/15). A run with Gemini enabled hit the API's request quota and fell back to deterministic responses, so live Gemini phrasing still needs another successful run to verify.
