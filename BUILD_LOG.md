# Build log

Track 02: Payment reconciliation. This file is written for the reviewer and for me: what I understood, what I decided and why, what went wrong, and what is still weak.

Live app: <https://rupee-trace.onrender.com> · Repository: <https://github.com/NileshGupta123/rupee-trace>

## 1. The problem as I understood it

Finance has to prove three things: every order was paid, every rupee reached the bank, and every refund reached the customer. Today that is a spreadsheet at month end, so problems surface weeks late or never.

The hard part is not matching rows. It is deciding what counts as a *problem*. A settlement that is two days late is normal. One that is thirty days late is not. A customer charged twice is a problem, unless the extra charge was already refunded. The system has to know the difference, say why, and never call money "received" without evidence.

I built it around three rules, and every other decision follows from them:

1. **Evidence before belief.** Received means a gateway settlement line and a matching bank credit.
2. **Late is not lost.** Money inside its normal window is "in transit", not an exception.
3. **Every rupee is accounted for.** `expected = settled + in transit + exceptions`. Anything left over becomes an `UNEXPLAINED_SHORTFALL`, so the totals cannot be quietly wrong.

## 2. How it fits together

```mermaid
flowchart LR
    F[Monthly files] -->|type detected from columns| I[Ingest]
    W[Webhooks] -->|HMAC verified, idempotent| S[Provisional state]
    I --> DB[(Database)]
    S --> DB
    DB --> R[31 reconciliation rules]
    R --> T[Tie-out and cash bridge]
    R --> E[Exceptions]
    T --> UI[Dashboard]
    E --> UI
    E --> C[exceptions.csv]
    E --> A[Alerts]
    DB --> Q[Ask the Ledger]
    Q --> UI
```

Stack: FastAPI, SQLAlchemy 2.0, Postgres (Neon) in production and SQLite locally, pandas for reading files, pytest, httpx for the outgoing calls. One static dashboard page that reads the JSON API. Hosted on Render.

## 3. Key decisions

**Money is integer paise.** Razorpay sends paise, Cashfree sends rupees as decimals. Everything is converted once, on the way in, through `Decimal`. Floats would have broken "to the rupee" within a few thousand rows.

**All times are stored in UTC and day boundaries are judged in IST.** The brief says the month is in IST but the Razorpay export is cut in UTC. Mixing them silently is the most likely way to get a wrong answer.

**Webhooks are provisional state, not truth.** They are used to link a payment to its order and to see failures early. They never mark money as received. This follows the brief's limit directly.

**The webhook endpoint is idempotent and order-independent.** Duplicate event IDs return `200` and change nothing. The newest event time wins, so a late older event is stored as `stale` and cannot overwrite a newer state. The same `apply_event` function serves the HTTP endpoint and the file replay, so both paths behave the same.

**Signature before anything else.** The HMAC is checked on the raw bytes, in constant time, before the JSON is parsed. With no secret configured the endpoint returns `503` instead of accepting everything.

**Refunded duplicates are not exceptions.** Four customers were charged twice and the extra amount was refunded. Flagging them would be noise that finance has to dismiss every month, and the answer key very likely scores false alarms. They are shown on the dashboard as "looked wrong, already explained" so nothing is hidden.

**Two chargebacks opened after the data's cut-off date are still flagged**, with a note that the deduction is still to come. The alternative, ignoring them, would hide ₹2,545.75 that finance should know is coming out of a future settlement.

**Rules are plain Python functions, not a language model.** Every exception has an explanation sentence built from the actual numbers. The windows (3 days for settlement, 2 for the bank credit, 10 for COD) are named constants at the top of one file, so each one can be explained in the interview and changed in a live edit.

**A new month needs no code.** Every row has a `period`. File types are detected from their columns. Loading deletes and re-inserts per period, so uploading twice gives the same answer.

**The tie-out has a safety net.** If the three buckets do not add up to the expected amount, the gap is reported as `UNEXPLAINED_SHORTFALL`. On November it is ₹0.00, and a test would fail if a rule started to leak money.

**Alerts only when there is something new.** The first run of a month sends one summary. After that only new high-priority exceptions are announced, so people do not learn to ignore the channel. A failing channel never breaks reconciliation. I chose ntfy.sh (no account) and kept Telegram as a second channel.

**Ask the Ledger keeps the model away from the money.** A language model is good at understanding a question and bad at arithmetic it cannot check. So the model only picks one of 9 fixed read-only checks and fills the arguments. Code runs the check, computes every number and writes the sentence. The arguments are validated against allow-lists, and an unknown or missing choice is a refusal. If the model fails or has no key, a keyword router answers instead. The reply always shows which check ran and who chose it. This is the one place a model is used, and it cannot change a figure.

## 4. Cases found beyond the brief

- **The UTC boundary.** The Razorpay export is the calendar month in UTC, so 22 payments from the first hours of 1 November IST are missing from it. A naive system flags 22 orders as "paid without a payment record". The webhook feed contains those payments, so they are linked to their orders and noted, not flagged. A test pins the difference (22 false alarms without the webhooks, none with them).
- **December payments.** 9 captured payments dated 1 December IST belong to December orders. They are ignored for November and listed in a note.
- **Duplicates that are already fixed.** 4 of 8 double charges were refunded. Only the other 4 are exceptions.
- **A bank transfer that is short by exactly ₹250.** The settlement reached the bank for less than the gateway said, and the explanation states both amounts.
- **A settlement batch that never reached the bank** (₹79,720.43, the largest single item).
- **Six payments for order IDs that do not exist in the store.**
- **Settlement carry-over.** Settlement lines in the first days of the month that belong to payments from the previous month are set aside as carry-over, not flagged as unknown.
- **Short and late COD remittances**, which are different problems: late means the courier is sitting on the cash, short means the courier sent less than it collected.

## 5. Deployment

Render (free web service) with a Neon Postgres database. Secrets (`DATABASE_URL`, `WEBHOOK_SECRET`, `ADMIN_TOKEN`, the Groq key and the ntfy topic) are environment variables on Render and in a git-ignored `.env` locally. Nothing secret is in the repository.

After deploying I ran the supplied emitter against the live URL and loaded the full November month through the dashboard. The live result matches the local one: 50 exceptions, tie-out balanced, ₹0.00 unexplained.

## 6. Where the AI got it wrong, and what I found myself

I built this with Claude. These problems were caught by running the code and the live service, not by reading the code:

- **A wrong key in the summary printer.** The command-line summary read the tie-out balance from the wrong place in the result and crashed with `KeyError: 'balanced'` on the first full run.
- **A deprecated call in a test.** `datetime.utcfromtimestamp` raised a deprecation warning. Replaced with a timezone-aware version.
- **A missing column on the webhook audit table.** The first version of the endpoint did not store the raw request body, which the table requires. Five tests failed at once, which is how it was found.
- **A wrong guess about speed.** The webhook replay looked stuck on Windows. It was not the server: `localhost` resolved to IPv6 first and every request waited for it to fail. Using `127.0.0.1` took 100 events to about 2 seconds, where 20 events had been taking around a minute.
- **A real security bug in the webhook endpoint.** A rejected request (bad signature) was stored under its event ID, and later requests with the same ID were treated as duplicates. Anyone could send an unsigned request with a chosen event ID and make the endpoint ignore the genuine event that arrived afterwards. I found it on the live service: the emitter got `200` for 51 events but the stats showed nothing applied, because my own earlier attempts with a wrong secret had reserved those IDs. The fix is that a rejected attempt no longer blocks the genuine event, and a test now reproduces the attack. Breaking the fix makes that test fail.
- **Tests that read my real `.env`.** The alert tests passed on a clean machine and failed on mine, because my real `NTFY_TOPIC` leaked in and caused an extra call. Fixed with a fixture that clears alert settings for every test.
- **Stray spaces in secrets.** A key pasted after `KEY= value` kept its space and the signature check failed with `401` for a long time. Settings are now trimmed, and the stats endpoint reports the length (never the value) of the webhook secret, which is what finally exposed the mismatch.
- **Masked values.** Copying a secret from the hosting dashboard copies the masked dots, not the value. I now generate secrets locally, put them in `.env` and paste them into the host, so there is always a local copy to compare with.
- **Database in the wrong region.** The database was in Singapore and the web service in Oregon, so every statement paid a round trip across the Pacific and a month upload took several minutes. Recreating the database in the same region brought it down to seconds.
- **A shared outgoing address.** ntfy.sh answers `429` to the hosted service because other apps share its address. The alert code reports the failure and continues, which is the behaviour I wanted, but the live alert does not currently arrive. See section 7.
- **Underestimating the task.** The track looked easy at first. It is not: the depth is in the hidden exception types and in being correct on a different month, which is why the rules are tested one at a time on small scenarios.

I do not treat any output as correct because it ran. The test suite (115 tests) pins the exact count and amount of every issue type on the real data. Rules were broken on purpose to confirm the tests notice: the settlement window, the COD window, the duplicate check, the refund check, the alert rule and the argument checks in Ask the Ledger.

## 7. What is fragile or unfinished

- **Live alerts.** ntfy works from a local machine but is rate limited from the hosted tier (`HTTP 429`). Telegram is implemented and tested but I could not finish setting up the bot, so it is not configured in the live deployment. The honest fix is an ntfy access token or a different channel.
- **The business windows are constants.** Real settlement and courier terms differ per gateway and courier. A real system would store them as settings.
- **Matching is by IDs and amounts.** If a gateway reused a payment ID or changed its file format, ingestion would report an unrecognised file rather than guess.
- **Webhook state is global across months.** A payment ID is unique, so this is correct, but it means one month's replay can change what another month's reconciliation sees.
- **Webhook replay on a loaded month is mostly `stale`.** The feed is loaded with the month, so a replay finds newer-or-equal state already there and changes nothing. That is the intended rule, but it means the replay shows idempotency rather than new data.
- **No login.** Reading is open, and changing data can be protected with an `ADMIN_TOKEN`. A real deployment would use proper accounts.
- **Ask the Ledger has no memory** of earlier questions and covers 9 kinds of question. Anything else is refused.
- **The free hosting tier sleeps.** The first request after idle time is slow.
- **The phone layout of the exception list is cramped.** It is usable but built for desktop.

## 8. Cost

Every service used is on a free tier: Render, Neon, ntfy.sh and Groq. No money was spent.

## 9. Output files

| File | What it is |
|---|---|
| [`output/exceptions.csv`](output/exceptions.csv) | The 50 exceptions for November 2026, columns `issue_type,order_id,payment_id,amount,explanation` |
| [`README.md`](README.md) | How to run it, how reviewers can try it, the rules, the API |
| `tests/` | 115 automated tests, including the real November data |

## 10. AI tools used

- **Claude (Anthropic)** for design discussion, writing code and tests, and reviewing results. I ran every command myself, read the outputs, and verified the numbers against the data.
- **Groq, `openai/gpt-oss-120b`** at runtime, only inside Ask the Ledger, to choose which fixed check answers a question. It never computes or sees an amount.