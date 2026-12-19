# RupeeTrace

**Prove that every order was paid, every rupee reached the bank, and every refund reached the customer, and find the ones that did not.**

RupeeTrace is a payment reconciliation system for an online beauty brand that takes about 5,000 orders a month through two payment gateways and cash on delivery. It matches store orders, gateway payments, settlements, refunds, chargebacks, courier COD remittances and the bank statement, then gives finance a prioritised list of every exception with the order, the money at stake and a one-sentence reason.

> Built for the Pilgrim AI Intern challenge, Track 02: Payment reconciliation. All data is fictional.

| | |
|---|---|
| **Live app** | _added after deployment_ |
| **Webhook endpoint** | `POST /webhooks/payments` (HMAC-SHA256 signed) |
| **Exceptions file** | [`output/exceptions.csv`](output/exceptions.csv) |
| **Build notes** | [`BUILD_LOG.md`](BUILD_LOG.md) |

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
- **Always 2xx for valid events**, so the gateway does not keep retrying them.
- **Fails closed.** With no `WEBHOOK_SECRET` configured the endpoint answers `503` instead of accepting anything.
- **Audited.** Every request, including rejected ones, is stored with its outcome.

Running the supplied emitter against the app: `3740 requests, 3739 returned 2xx`. The one non-2xx is the forged event.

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

Secrets are read from environment variables only. `.env` is git-ignored.

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | Postgres in production. Defaults to a local SQLite file. |
| `WEBHOOK_SECRET` | Shared secret for webhook signatures. Required for the endpoint to accept events. |
| `ADMIN_TOKEN` | Optional. When set, uploading and re-running checks need the header `X-Admin-Token`. |
| `GROQ_API_KEY` | Language model key for question answering (planned). |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Alerts for new high-priority exceptions (planned). |

---

## API

| Method and path | What it does |
|---|---|
| `GET /` | The finance dashboard |
| `GET /health` | Liveness check |
| `POST /webhooks/payments` | Receive one signed gateway event |
| `GET /api/webhooks/stats` | How many events arrived and what happened to them |
| `GET /api/periods` | Months that have data |
| `POST /api/periods/{period}/upload` | Upload CSV files and an optional `.jsonl` webhook feed, then run the checks |
| `POST /api/periods/{period}/reconcile` | Run all checks again on the loaded data |
| `GET /api/periods/{period}/summary` | Tie-out, in-transit money, resolved items, counts per issue type |
| `GET /api/periods/{period}/exceptions` | Stored exceptions, most important first. Filters: `issue_type`, `priority` |
| `GET /api/periods/{period}/exceptions.csv` | Download `issue_type,order_id,payment_id,amount,explanation` |

Interactive API docs are at `/docs`.

---

## Project layout

```
app/
  main.py            FastAPI app and dashboard route
  api.py             Upload, reconcile, summary, exceptions, CSV export
  webhooks.py        Signed webhook endpoint
  security.py        HMAC signature check and admin token
  webhook_state.py   Turns events into provisional payment and refund state
  ingest.py          File detection and loading into the database
  reconcile.py       The rules, the tie-out and the CSV export
  models.py          Tables
  db.py, config.py   Database engine and settings
  static/index.html  Dashboard (one self-contained page)
tests/               Automated tests, including the real November data
tools/               The supplied webhook emitter
data/2026-11/        The supplied month of files
output/exceptions.csv
```

---

## Testing

More than 60 automated tests. Each rule has a small synthetic scenario that isolates it (a clean order, a failed payment, an unrefunded duplicate, a short COD remittance, and so on), plus tests against the real November data that pin the exact count of every issue type and the tie-out. Four rules were also broken on purpose (the settlement window, the COD window, the duplicate check and the refund check) to confirm a test fails each time, so the tests are not just agreeing with the code.

---

## Known limits

- The dashboard reads from the same database the webhooks write to. Webhook state is shared across months, because a payment ID is unique.
- The free hosting tier sleeps when idle, so the first request after a pause can be slow. Gateways retry non-2xx responses, so a slow wake-up does not lose events.
- Reconciliation runs on demand over one month at a time. It takes well under a second for 5,000 orders. A much larger volume would need batching.
- Rules compare against fixed windows (3, 2 and 10 days). A real deployment would let finance tune them per gateway and courier.