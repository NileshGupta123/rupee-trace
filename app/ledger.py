"""Ask the Ledger: questions about a month in plain English.

The language model is only a router. It reads the question and picks ONE of the
fixed, read-only functions below and fills in its arguments. Every number in the
answer is computed by those functions from the reconciliation result, and the
answer sentence is written by code. The model never sees the money and never
does arithmetic, so it cannot make a number up.

Safety rules
- Arguments are validated against allow-lists before anything runs.
- If the model picks no tool, or something unknown, the question is refused.
- If the model service is down or not configured, a small keyword router
  answers the common questions instead.
- Nothing here can change data. All functions only read.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import models as m
from app.config import settings
from app.reconcile import PRIORITY, PRIORITY_RANK, ReconResult, reconcile, rs

ISSUE_TYPES = sorted(PRIORITY)
PRIORITIES = ["HIGH", "MEDIUM", "LOW"]
CHANNELS = ["total", "prepaid", "cod"]
MAX_ROWS = 20
ORDER_ID = re.compile(r"\bPG\d{5,7}\b", re.IGNORECASE)

REFUSAL = (
    "I can only answer questions about this month's reconciliation: totals, "
    "exceptions, a specific order, money in transit, or the bank bridge. "
    "Try: \"What is the biggest exception?\" or \"Why is order PG102851 flagged?\""
)

# ----------------------------------------------------------------------------
# Tool descriptions given to the model
# ----------------------------------------------------------------------------

TOOLS = [
    {"type": "function", "function": {
        "name": "get_totals",
        "description": "Money expected from orders, settled, in transit and tied to exceptions, plus the unexplained gap.",
        "parameters": {"type": "object", "properties": {
            "channel": {"type": "string", "enum": CHANNELS, "description": "total (default), prepaid or cod"}}}}},
    {"type": "function", "function": {
        "name": "count_exceptions",
        "description": "How many exceptions there are and how much money they involve, optionally for one issue type or priority.",
        "parameters": {"type": "object", "properties": {
            "issue_type": {"type": "string", "enum": ISSUE_TYPES},
            "priority": {"type": "string", "enum": PRIORITIES}}}}},
    {"type": "function", "function": {
        "name": "list_exceptions",
        "description": "List exceptions, biggest first, optionally filtered by issue type, priority, order id or a minimum amount in rupees.",
        "parameters": {"type": "object", "properties": {
            "issue_type": {"type": "string", "enum": ISSUE_TYPES},
            "priority": {"type": "string", "enum": PRIORITIES},
            "order_id": {"type": "string"},
            "min_amount_rupees": {"type": "number"},
            "limit": {"type": "integer", "description": "1 to 20"}}}}},
    {"type": "function", "function": {
        "name": "explain_order",
        "description": "Everything wrong, or already explained, about one store order, for example PG102851.",
        "parameters": {"type": "object", "properties": {
            "order_id": {"type": "string"}}, "required": ["order_id"]}}},
    {"type": "function", "function": {
        "name": "top_exceptions",
        "description": "The biggest exceptions by money.",
        "parameters": {"type": "object", "properties": {
            "n": {"type": "integer", "description": "1 to 20"}}}}},
    {"type": "function", "function": {
        "name": "get_in_transit",
        "description": "Money that is not an exception yet because it is still inside the normal settlement, courier or bank window.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "get_cash_bridge",
        "description": "Gross payments, fees and GST, refunds and chargebacks, net settled and what reached the bank.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "get_resolved",
        "description": "Items that looked wrong but are already explained, such as duplicate charges that were refunded.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "list_issue_types",
        "description": "Which kinds of problems were found this month and how many of each.",
        "parameters": {"type": "object", "properties": {}}}},
]

SYSTEM_PROMPT = (
    "You route questions about one month of payment reconciliation to exactly one tool. "
    "Never answer from your own knowledge and never do arithmetic. "
    "If the question is not about this month's reconciliation, call no tool."
)


# ----------------------------------------------------------------------------
# Argument checking
# ----------------------------------------------------------------------------

class BadArguments(ValueError):
    """The model asked for something the allow-lists do not permit."""


def _clean_enum(args: dict, key: str, allowed: list[str]) -> Optional[str]:
    value = args.get(key)
    if value in (None, ""):
        return None
    value = str(value).strip().upper() if key != "channel" else str(value).strip().lower()
    if value not in allowed:
        raise BadArguments(f"'{value}' is not a valid {key}")
    return value


def _clean_int(args: dict, key: str, default: int) -> int:
    value = args.get(key)
    if value in (None, ""):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise BadArguments(f"{key} must be a whole number")
    return max(1, min(number, MAX_ROWS))


def _clean_order(args: dict) -> Optional[str]:
    value = args.get("order_id")
    if value in (None, ""):
        return None
    match = ORDER_ID.search(str(value))
    if not match:
        raise BadArguments("order_id must look like PG102851")
    return match.group(0).upper()


# ----------------------------------------------------------------------------
# The fixed functions. Each returns {"answer": text, "data": ...}.
# ----------------------------------------------------------------------------

def _row(issue) -> dict:
    return {
        "issue_type": issue.issue_type, "priority": issue.priority,
        "order_id": issue.order_id, "payment_id": issue.payment_id,
        "amount_paise": issue.amount_paise, "explanation": issue.explanation,
    }


def _filtered(result: ReconResult, issue_type=None, priority=None, order_id=None, min_paise=0):
    rows = [
        i for i in result.issues
        if (not issue_type or i.issue_type == issue_type)
        and (not priority or i.priority == priority)
        and (not order_id or i.order_id == order_id)
        and i.amount_paise >= min_paise
    ]
    return sorted(rows, key=lambda i: (-i.amount_paise, PRIORITY_RANK[i.priority], i.issue_type, i.order_id))


def _describe(issue_type, priority) -> str:
    parts = []
    if priority:
        parts.append(f"{priority} priority")
    if issue_type:
        parts.append(issue_type)
    return " ".join(parts) if parts else "all"


def get_totals(result: ReconResult, session: Session, args: dict) -> dict:
    channel = _clean_enum(args, "channel", CHANNELS) or "total"
    t = result.tieout[channel]
    label = {"total": "all orders", "prepaid": "prepaid orders", "cod": "cash on delivery orders"}[channel]
    answer = (
        f"For {label} in {result.period}: expected {rs(t['expected'])} = settled {rs(t['settled'])} "
        f"+ in transit {rs(t['in_transit'])} + exceptions {rs(t['shortfall'])}."
    )
    if channel == "total":
        answer += f" Unexplained: {rs(result.tieout['unexplained_paise'])}."
    return {"answer": answer, "data": {"channel": channel, **t}}


def count_exceptions(result: ReconResult, session: Session, args: dict) -> dict:
    issue_type = _clean_enum(args, "issue_type", ISSUE_TYPES)
    priority = _clean_enum(args, "priority", PRIORITIES)
    rows = _filtered(result, issue_type, priority)
    money = sum(i.amount_paise for i in rows)
    answer = f"{len(rows)} exceptions ({_describe(issue_type, priority)}) involving {rs(money)} in {result.period}."
    return {"answer": answer, "data": {"count": len(rows), "amount_paise": money}}


def _lines(rows) -> str:
    return "\n".join(
        f"{n}. {i.issue_type} {rs(i.amount_paise)} ({i.order_id or i.payment_id or '-'}): {i.explanation}"
        for n, i in enumerate(rows, start=1)
    )


def list_exceptions(result: ReconResult, session: Session, args: dict) -> dict:
    issue_type = _clean_enum(args, "issue_type", ISSUE_TYPES)
    priority = _clean_enum(args, "priority", PRIORITIES)
    order_id = _clean_order(args)
    limit = _clean_int(args, "limit", 10)
    min_paise = 0
    if args.get("min_amount_rupees") not in (None, ""):
        try:
            min_paise = max(0, int(round(float(args["min_amount_rupees"]) * 100)))
        except (TypeError, ValueError):
            raise BadArguments("min_amount_rupees must be a number")
    rows = _filtered(result, issue_type, priority, order_id, min_paise)
    if not rows:
        return {"answer": "No exceptions match that.", "data": {"rows": []}}
    shown = rows[:limit]
    head = f"Showing {len(shown)} of {len(rows)} exceptions, biggest first:"
    return {"answer": head + "\n" + _lines(shown), "data": {"total": len(rows), "rows": [_row(i) for i in shown]}}


def top_exceptions(result: ReconResult, session: Session, args: dict) -> dict:
    n = _clean_int(args, "n", 5)
    rows = _filtered(result)[:n]
    if not rows:
        return {"answer": "There are no exceptions.", "data": {"rows": []}}
    return {"answer": f"The {len(rows)} biggest exceptions:\n" + _lines(rows), "data": {"rows": [_row(i) for i in rows]}}


def explain_order(result: ReconResult, session: Session, args: dict) -> dict:
    order_id = _clean_order(args)
    if not order_id:
        raise BadArguments("order_id is required")
    issues = _filtered(result, order_id=order_id)
    resolved = [r for r in result.resolved if r.get("order_id") == order_id]
    exists = session.execute(
        select(m.Order.id).where(m.Order.period == result.period, m.Order.order_id == order_id)
    ).first()
    parts = []
    if issues:
        parts.append(f"Order {order_id} has {len(issues)} exception(s):\n" + _lines(issues))
    if resolved:
        parts.append("Already explained: " + " ".join(f"{r['note']} ({rs(r['amount_paise'])})" for r in resolved))
    if not parts:
        parts.append(
            f"Order {order_id} has no exceptions in {result.period}; it reconciled cleanly."
            if exists else f"Order {order_id} is not in the {result.period} orders."
        )
    return {"answer": "\n".join(parts), "data": {"order_id": order_id, "exceptions": [_row(i) for i in issues],
                                                   "resolved": resolved, "in_orders": bool(exists)}}


def get_in_transit(result: ReconResult, session: Session, args: dict) -> dict:
    it = result.in_transit
    answer = (
        f"Still inside the normal window, so not exceptions: gateway payouts {it['payments']['count']} items "
        f"({rs(it['payments']['amount_paise'])}), COD cash {it['cod']['count']} orders ({rs(it['cod']['amount_paise'])}), "
        f"bank credits {it['bank']['count']} items ({rs(it['bank']['amount_paise'])})."
    )
    return {"answer": answer, "data": it}


def get_cash_bridge(result: ReconResult, session: Session, args: dict) -> dict:
    b = result.tieout["cash_bridge"]
    answer = (
        f"Gross payments {rs(b['gross_payments'])} - fees and GST {rs(b['fees_and_gst'])} "
        f"- refunds {rs(b['refunds_deducted'])} - chargebacks {rs(b['chargebacks_deducted'])} "
        f"= net settled {rs(b['settled_net'])}. Bank credits found {rs(b['credited'])}, "
        f"in transit {rs(b['in_transit'])}, payouts with a bank exception {rs(b['exceptions'])}. "
        f"The bridge {'balances' if b['balanced'] else 'does NOT balance'}."
    )
    return {"answer": answer, "data": b}


def get_resolved(result: ReconResult, session: Session, args: dict) -> dict:
    if not result.resolved:
        return {"answer": "Nothing was set aside as already explained.", "data": {"rows": []}}
    lines = "\n".join(f"{n}. {r['order_id']} {rs(r['amount_paise'])}: {r['note']}" for n, r in enumerate(result.resolved, 1))
    return {"answer": f"{len(result.resolved)} items looked wrong but are already explained:\n{lines}", "data": {"rows": result.resolved}}


def list_issue_types(result: ReconResult, session: Session, args: dict) -> dict:
    counts = result.counts()
    if not counts:
        return {"answer": "No problems were found.", "data": {"types": []}}
    ordered = sorted(counts.items(), key=lambda kv: -kv[1]["amount_paise"])
    lines = "\n".join(f"- {k}: {v['count']} ({rs(v['amount_paise'])})" for k, v in ordered)
    return {"answer": f"{len(counts)} kinds of problems this month:\n{lines}",
            "data": {"types": [{"issue_type": k, **v} for k, v in ordered]}}


FUNCTIONS: dict[str, Callable[[ReconResult, Session, dict], dict]] = {
    "get_totals": get_totals, "count_exceptions": count_exceptions, "list_exceptions": list_exceptions,
    "explain_order": explain_order, "top_exceptions": top_exceptions, "get_in_transit": get_in_transit,
    "get_cash_bridge": get_cash_bridge, "get_resolved": get_resolved, "list_issue_types": list_issue_types,
}


# ----------------------------------------------------------------------------
# Choosing the function: the model first, keywords as the backup
# ----------------------------------------------------------------------------

Choice = tuple  # (tool name or None, arguments dict)


def choose_with_model(question: str, client: Any = None) -> Choice:
    """Ask the language model which tool fits. Raises on any service problem."""
    if client is None:
        if not settings.groq_api_key:
            raise RuntimeError("no model key configured")
        from groq import Groq  # imported here so tests and key-less runs do not need the package

        client = Groq(api_key=settings.groq_api_key, timeout=15.0, max_retries=1)
    response = client.chat.completions.create(
        model=settings.groq_model,
        messages=[{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": question}],
        tools=TOOLS,
        tool_choice="auto",
        temperature=0,
    )
    message = response.choices[0].message
    calls = getattr(message, "tool_calls", None) or []
    if not calls:
        return None, {}
    call = calls[0]
    try:
        arguments = json.loads(call.function.arguments or "{}")
    except json.JSONDecodeError:
        arguments = {}
    return call.function.name, arguments if isinstance(arguments, dict) else {}


def choose_with_keywords(question: str) -> Choice:
    """A small rule-based router, used when the model is unavailable."""
    q = question.lower()
    order = ORDER_ID.search(question)
    if order:
        return "explain_order", {"order_id": order.group(0)}
    for issue_type in ISSUE_TYPES:
        if issue_type.lower().replace("_", " ") in q or issue_type.lower() in q:
            return ("list_exceptions" if re.search(r"\b(list|show|which|what)\b", q) else "count_exceptions"), {"issue_type": issue_type}
    if re.search(r"in transit|on its way|still coming|pending", q):
        return "get_in_transit", {}
    if re.search(r"bridge|bank|fees|gst|gross|net settled", q):
        return "get_cash_bridge", {}
    if re.search(r"already explained|resolved|refunded duplicate", q):
        return "get_resolved", {}
    if re.search(r"biggest|largest|top|most", q):
        return "top_exceptions", {}
    if re.search(r"high priority|urgent|critical", q):
        return "list_exceptions", {"priority": "HIGH"}
    if re.search(r"kinds|types|categories|breakdown", q):
        return "list_issue_types", {}
    channel = "cod" if re.search(r"\bcod\b|cash on delivery", q) else "prepaid" if "prepaid" in q else None
    if re.search(r"total|how much|expected|received|settled|tie|balance|unexplained", q):
        return "get_totals", ({"channel": channel} if channel else {})
    if re.search(r"how many|count|exceptions|problems|issues", q):
        return "count_exceptions", {}
    return None, {}


def ask(
    session: Session,
    period: str,
    question: str,
    chooser: Optional[Callable[[str], Choice]] = None,
) -> dict:
    """Answer one question. Returns the answer plus how it was answered."""
    question = question.strip()
    source = "model"
    try:
        name, args = (chooser or choose_with_model)(question)
    except Exception:  # any model problem falls back to keywords, never to a guess
        name, args = choose_with_keywords(question)
        source = "keywords"

    if name is None:
        return {"answer": REFUSAL, "tool": None, "arguments": {}, "data": None, "source": source}
    if name not in FUNCTIONS:
        return {"answer": REFUSAL, "tool": None, "arguments": {}, "data": None, "source": source}

    result = reconcile(session, period)
    try:
        output = FUNCTIONS[name](result, session, args)
    except BadArguments as error:
        return {"answer": f"I could not run that: {error}.", "tool": name, "arguments": args, "data": None, "source": source}
    return {"answer": output["answer"], "tool": name, "arguments": args, "data": output["data"], "source": source}