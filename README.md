# RupeeTrace

**Prove that every order was paid, every rupee reached the bank, and every refund reached the customer, and find the ones that did not.**

RupeeTrace is a payment reconciliation system for an online beauty brand that takes about 5,000 orders a month through two payment gateways and cash on delivery. It matches store orders, gateway payments, settlements, refunds, chargebacks, courier COD remittances and the bank statement, then gives finance a prioritised list of every exception with the order, the money at stake and a one-sentence reason.

> Built for the Pilgrim AI Intern challenge, Track 02: Payment reconciliation. All data is fictional.

| | |
|---|---|
| **Live app** | <https://rupee-trace.onrender.com> |
| **Webhook endpoint** | `POST https://rupee-trace.onrender.com/webhooks/payments` (HMAC-SHA256 signed) |
| **Exceptions file** | [`output/exceptions.csv`](output/exceptions.csv) |
| **Build notes** | [`BUILD_LOG.md`](BUILD_LOG.md) |

> The free hosting tier sleeps when idle. If the first page load takes 30 to 50 seconds, that is the service waking up.

---

## For reviewers: how to try it

1. **Open the live app.** The dashboard, the exception list, the CSV download and *Ask the Ledger* are open to read. November 2026 is already loaded.
2. **Replay the webhooks.** Run the supplied emitter against the live endpoint. The webhook secret and the admin token are in the reviewer-access notes of the submission form. They are deliberately not in this repository.

   ```
   python tools/webhook_emitter.py --url https://rupee-trace.onrender.com/webhooks/payments --secret <WEBHOOK_SECRET> --events data/2026-11/webhook_events.jsonl
   ```

   Then open `GET /api/webhooks/stats` to see what happened to every event. The forged event in the feed is rejected with `401`.
3. **Load a different month.** Use *Upload month* on the dashboard (it asks for the admin token), choose the month, and select all the files of that month, including the bank statement and the `.jsonl` webhook feed. File types are detected from their columns. The checks run when the upload finishes.
4. **Download the answer.** `GET /api/periods/2026-11/exceptions.csv` has exactly `issue_type,order_id,payment_id,amount,explanation`.

---

## The result on November 2026

Run on the supplied month (5,000 orders, about 3,500 gateway payments, 3,619 webhook events):

| | Amount |
|---|---:|
| Expected from orders | ₹54,80,521.05 |
| Settled, with evidence | ₹52,73,233.45 |
| In transit, still inside the normal window | ₹1,85,327.35 |
| In exceptions | ₹21,960.25 |
| **Unexplained** | **₹0.00** |

`expected = settled + in transit + exceptions`, to the paisa, for prepaid orders, COD orders and in total. A second check ties gateway payouts to the bank: gross payments − fees and GST − refunds − chargebacks = net settled = bank credits + exceptions.

**50 exceptions found:**

| Issue | Count | Amount (₹) |
|---|---:|---:|
| `SETTLEMENT_NOT_IN_BANK` | 1 | 79,720.43 |
| `COD_REMITTANCE_OVERDUE` | 10 | 10,131.55 |
| `MISSING_SETTLEMENT` | 7 | 6,518.85 |
| `DUPLICATE_PAYMENT` | 4 | 6,262.60 |
| `PAYMENT_FOR_UNKNOWN_ORDER` | 6 | 4,293.00 |
| `PAID_BUT_PAYMENT_FAILED` | 5 | 4,109.85 |
| `REFUND_FAILED` | 4 | 2,693.70 |
| `CHARGEBACK_NOT_DEDUCTED` | 2 | 2,545.75 |
| `PAYMENT_AMOUNT_MISMATCH` | 5 | 650.00 |
| `COD_SHORT_REMITTANCE` | 5 | 550.00 |
| `SETTLEMENT_BANK_AMOUNT_MISMATCH` | 1 | 250.00 |

Four more charges looked wrong but are **not** exceptions: customers were charged twice and the extra amount was already refunded. They are shown separately as "looked wrong, already explained".

---

## How it works

```mermaid
flowchart LR
    subgraph Inputs
      F[Monthly files<br/>orders, payments, settlements,<br/>refunds, chargebacks, COD, bank]
      W[Gateway webhooks<br/>signed events]
    end
    F -->|upload, type detected from columns| I[Ingest<br/>integer paise, UTC times]
    W -->|HMAC check, idempotent| S[Provisional webhook state]
    I --> DB[(Postgres / SQLite)]
    S --> DB
    DB --> R[Reconciliation rules<br/>31 issue types]
    R --> T[Tie-out<br/>expected = settled + in transit + exceptions]
    R --> E[Exceptions<br/>priority, amount, explanation]
    T --> UI[Dashboard]
    E --> UI
    E --> C[exceptions.csv]
    E --> A[Alerts<br/>ntfy / Telegram]
    DB --> Q[Ask the Ledger<br/>model picks a check, code computes]
    Q --> UI
```

### The idea that drives every rule: evidence before belief

- A payment is **received** only when it appears in a gateway settlement **and** that settlement appears as a bank credit of the right amount.
- A **webhook is a hint, never proof.** It can link a payment to an order, but it never marks money as received.
- **Late is not lost.** Money still inside the normal window (settlement within 3 days, COD remittance within 10 days of delivery) is reported as *in transit*, not as an exception.
- **Every rupee is accounted for.** Any gap that no rule explains becomes an `UNEXPLAINED_SHORTFALL`, so the tie-out cannot silently be wrong.

### Traps in the data, and how they are handled

| Trap | What the system does |
|---|---|
| Razorpay is in **paise and UTC**, Cashfree in **rupees and IST** | Everything is stored as integer paise and UTC. No floats anywhere in the money path. |
| The Razorpay export is cut at midnight **UTC**, so 22 payments from the first hours of 1 November IST are missing | Webhooks link those payments to their orders. They are not flagged, and a note says why. |
| 9 payments dated 1 December IST belong to December orders | Ignored for November, listed in a note. |
| Customers charged twice | Extra charge already refunded: resolved. Not refunded: `DUPLICATE_PAYMENT`. |
| Orders marked paid when every payment attempt failed | `PAID_BUT_PAYMENT_FAILED` |
| A settlement batch that never reached the bank, and one that arrived ₹250 short | `SETTLEMENT_NOT_IN_BANK`, `SETTLEMENT_BANK_AMOUNT_MISMATCH` |
| Couriers that remit late or short | `COD_REMITTANCE_OVERDUE`, `COD_SHORT_REMITTANCE` |
| Failed refunds, and chargebacks not yet deducted | `REFUND_FAILED`, `CHARGEBACK_NOT_DEDUCTED` |
| Payments for order IDs that do not exist | `PAYMENT_FOR_UNKNOWN_ORDER` |

### Webhooks

`POST /webhooks/payments` is built to survive a real gateway:

- **Signature first.** HMAC-SHA256 over the raw request body, compared in constant time. A missing or wrong signature gets `401` and cannot touch any state. The forged event in the emitter is rejected.
- **Idempotent.** The same `X-Event-Id` delivered twice changes nothing and still gets `200`.
- **Out of order.** The newest event time wins. A late, older event is recorded as `stale` and never overwrites newer state.
- **Forgeries cannot poison event IDs.** A rejected request is audited, but it does not reserve its event ID. The genuine event with the same ID is still processed.
- **Always 2xx for valid events**, so the gateway does not keep retrying them.
- **Fails closed.** With no `WEBHOOK_SECRET` configured the endpoint answers `503` instead of accepting anything. A body over 64 KB gets `413`. A signed but malformed event gets `400`.
- **Audited.** Every request, including rejected ones, is stored with its outcome and raw body.

Running the supplied emitter against the app: `3740 requests, 3739 returned 2xx`. The one non-2xx is the forged event.

### Alerts

When the checks run, RupeeTrace can push a notification so finance does not have to open the dashboard.

- The **first run** of a month sends one summary. After that, an alert is sent **only for new high-priority exceptions**, so the same problem is never announced twice.
- Channels: **ntfy.sh** (no account, set `NTFY_TOPIC`) and **Telegram** (set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`). Either, both or neither can be configured.
- A failing channel **never breaks reconciliation**. The result is reported as a status string instead.
- `POST /api/alerts/test` sends a test message (admin only).

Honest status: ntfy works from a local machine. From the hosted free tier, ntfy.sh currently answers `429` because many apps share the same outgoing address, and the app reports that as `failed: HTTP 429` and carries on. Telegram is implemented and tested but not configured in the live deployment.

### Ask the Ledger

A box on the dashboard where finance can ask in plain English: *"Why is order PG102851 flagged?"*, *"How much is still in transit?"*, *"Do the totals tie out?"*

The design keeps the model away from the money:

- The language model (Groq, `openai/gpt-oss-120b`, temperature 0) **only chooses one of 9 fixed, read-only checks** and fills in its arguments. It never sees an amount.
- **Code computes every number** and writes the answer sentence. The reply shows which check ran, with its arguments, and whether the model or a keyword rule chose it.
- Arguments are validated against allow-lists. If the model picks nothing or something unknown, the answer is a refusal. Off-topic questions are refused.
- If the model fails or no key is configured, a **keyword router** answers instead, so the feature degrades instead of breaking.
- Public but rate limited to 30 questions per minute.

The checks are `get_totals`, `count_exceptions`, `list_exceptions`, `explain_order`, `top_exceptions`, `get_in_transit`, `get_cash_bridge`, `get_resolved` and `list_issue_types`.

---

## Every issue type

| Group | Issue types |
|---|---|
| Payments | `PAID_BUT_PAYMENT_FAILED`, `PAID_WITHOUT_PAYMENT_RECORD`, `CAPTURED_BUT_ORDER_NOT_PAID`, `DUPLICATE_PAYMENT`, `PAYMENT_AMOUNT_MISMATCH`, `PAYMENT_FOR_UNKNOWN_ORDER` |
| Settlements | `MISSING_SETTLEMENT`, `SETTLEMENT_AMOUNT_MISMATCH`, `SETTLEMENT_FEE_MISMATCH`, `DUPLICATE_SETTLEMENT_ITEM`, `UNKNOWN_SETTLEMENT_ITEM` |
| Bank | `SETTLEMENT_NOT_IN_BANK`, `SETTLEMENT_BANK_AMOUNT_MISMATCH`, `UNMATCHED_BANK_CREDIT` |
| Refunds | `REFUND_FAILED`, `REFUND_FAILED_BUT_DEDUCTED`, `REFUND_NOT_DEDUCTED`, `REFUND_SETTLEMENT_MISMATCH`, `REFUND_EXCEEDS_PAYMENT`, `REFUND_FOR_UNKNOWN_ORDER`, `ORDER_REFUND_STATUS_MISMATCH` |
| Chargebacks | `CHARGEBACK_NOT_DEDUCTED`, `CHARGEBACK_WON_BUT_DEDUCTED` |
| Cash on delivery | `COD_REMITTANCE_OVERDUE`, `COD_SHORT_REMITTANCE`, `COD_COLLECTION_MISMATCH`, `COD_DUPLICATE_REMITTANCE`, `COD_REMITTANCE_UNKNOWN_ORDER`, `COD_BATCH_NOT_IN_BANK`, `COD_BATCH_BANK_AMOUNT_MISMATCH` |
| Safety net | `UNEXPLAINED_SHORTFALL` |

The November data only triggers 11 of these. The rest exist because next month's files will contain different mess, and each one is covered by a test written from a small synthetic scenario.

---

## A new month needs no code changes

Every table carries a `period` such as `2026-11`. Upload the next month's files and the same rules run on them.

- **File types are detected from their columns**, not their names.
- **Loading is idempotent.** Uploading a month twice replaces it, it does not double it.
- **Business windows are named constants** at the top of `app/reconcile.py` (`SETTLEMENT_SLA_DAYS`, `BANK_CREDIT_GRACE_DAYS`, `COD_REMIT_DAYS`).

---

## Deployment

The live app runs on **Render** (free web service, Oregon) with a **Neon** Postgres database (free tier, also Oregon). Keep the web service and the database in the same region: when they were in different regions, a month upload took several minutes instead of seconds.

- Build command: `pip install -r requirements.txt`
- Start command: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
- Every push to `main` redeploys.

---

## Run it locally

Requires Python 3.11 or newer.

```powershell
# Windows PowerShell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

```bash
# macOS or Linux
python -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

Set `WEBHOOK_SECRET` in `.env` to any random string:

```
python -c "import secrets; print(secrets.token_hex(16))"
```

**Reconcile a month from the command line** (loads the files and the webhook feed, prints the summary, writes `output/exceptions.csv`):

```
python -m app.reconcile data/2026-11
```

**Run the web app:**

```
python -m uvicorn app.main:app --port 8000
```

Open <http://127.0.0.1:8000/>. Upload the month with the *Upload month* button, or send it through the API.

**Replay the gateway webhooks** against the running app:

```
python tools/webhook_emitter.py --url http://127.0.0.1:8000/webhooks/payments --secret <your WEBHOOK_SECRET> --events data/2026-11/webhook_events.jsonl
```

> Windows tip: use `127.0.0.1`, not `localhost`. Windows tries IPv6 first and every request pays a delay, which makes the replay look stuck.

**Run the tests:**

```
python -m pytest -q
```

---

## Configuration

Secrets are read from environment variables only. `.env` is git-ignored. Values are trimmed of stray spaces.

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | Postgres in production. Defaults to a local SQLite file. |
| `WEBHOOK_SECRET` | Shared secret for webhook signatures. Required for the endpoint to accept events. |
| `ADMIN_TOKEN` | Optional. When set, uploading, re-running checks and the test alert need the header `X-Admin-Token`. |
| `GROQ_API_KEY` | Enables the language model in Ask the Ledger. Without it the keyword router answers. |
| `GROQ_MODEL` | Optional. Defaults to `openai/gpt-oss-120b`. |
| `NTFY_TOPIC`, `NTFY_SERVER` | ntfy.sh alerts. The topic works like a password, so keep it long and random. |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Telegram alerts for new high-priority exceptions. |

---

## API

| Method and path | What it does |
|---|---|
| `GET /` | The finance dashboard |
| `GET /health` | Liveness check |
| `POST /webhooks/payments` | Receive one signed gateway event |
| `GET /api/webhooks/stats` | How many events arrived and what happened to them |
| `GET /api/periods` | Months that have data |
| `POST /api/periods/{period}/upload` | Upload CSV files and an optional `.jsonl` webhook feed, then run the checks (admin) |
| `POST /api/periods/{period}/reconcile` | Run all checks again on the loaded data (admin) |
| `GET /api/periods/{period}/summary` | Tie-out, in-transit money, resolved items, counts per issue type |
| `GET /api/periods/{period}/exceptions` | Stored exceptions, most important first. Filters: `issue_type`, `priority` |
| `GET /api/periods/{period}/exceptions.csv` | Download `issue_type,order_id,payment_id,amount,explanation` |
| `POST /api/periods/{period}/ask` | Ask the Ledger a question in plain English |
| `POST /api/alerts/test` | Send a test alert (admin) |

Interactive API docs are at `/docs`.

---

## Project layout

```
app/
  main.py            FastAPI app and dashboard route
  api.py             Upload, reconcile, summary, exceptions, CSV export, ask, alerts test
  webhooks.py        Signed webhook endpoint
  security.py        HMAC signature check and admin token
  webhook_state.py   Turns events into provisional payment and refund state
  ingest.py          File detection and loading into the database
  reconcile.py       The rules, the tie-out and the CSV export
  alerts.py          ntfy and Telegram notifications
  ledger.py          Ask the Ledger: 9 read-only checks, router, answer writer
  models.py          Tables
  db.py, config.py   Database engine and settings
  static/index.html  Dashboard (one self-contained page, no external scripts)
tests/               Automated tests, including the real November data
tools/               The supplied webhook emitter
data/2026-11/        The supplied month of files
output/exceptions.csv
```

---

## Testing

115 automated tests. Each rule has a small synthetic scenario that isolates it (a clean order, a failed payment, an unrefunded duplicate, a short COD remittance, and so on), plus tests against the real November data that pin the exact count of every issue type and the tie-out. The webhook, upload, alert and Ask the Ledger layers have their own tests, including a forged request that tries to block a genuine event.

The tests were also attacked on purpose: breaking the settlement window, the COD window, the duplicate check, the refund check, the "new high-priority only" alert rule, and the argument validation in Ask the Ledger each made at least one test fail, so the tests are not just agreeing with the code.

---

## Known limits

- The dashboard reads from the same database the webhooks write to. Webhook state is shared across months, because a payment ID is unique.
- The free hosting tier sleeps when idle, so the first request after a pause can be slow. Gateways retry non-2xx responses, so a slow wake-up does not lose events.
- Reconciliation runs on demand over one month at a time. It takes well under a second for 5,000 orders. A much larger volume would need batching.
- Rules compare against fixed windows (3, 2 and 10 days). A real deployment would let finance tune them per gateway and courier.
- Alerts from the hosted free tier can be rate limited by ntfy.sh (see Alerts). Telegram is not configured in the live deployment.
- Ask the Ledger answers one question at a time and does not remember earlier questions.