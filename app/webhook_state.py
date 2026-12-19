"""Turn gateway webhook events into provisional payment and refund state.

A webhook is a real-time hint, not proof that money arrived. The state kept
here only says what a gateway announced. Reconciliation still waits for a
settlement line and a bank credit before it calls money "received".

The same `apply_event` function is used by the HTTP endpoint and by the
replay-file loader, so both paths behave identically:
- events may arrive late or out of order: the newest event time wins and an
  older event never overwrites a newer state,
- the same event delivered twice changes nothing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import models as m
from app.ingest import UTC, parse_iso, to_paise

PAYMENT_EVENTS = {"payment.captured": "captured", "payment.failed": "failed"}
REFUND_EVENTS = {"refund.processed": "processed", "refund.failed": "failed"}


@dataclass(frozen=True)
class ParsedEvent:
    """One webhook event in a single, validated shape."""

    event_type: str
    gateway: str
    payment_id: str
    order_id: Optional[str]
    refund_id: Optional[str]
    amount_paise: Optional[int]
    event_time: datetime  # UTC


def parse_event(payload: dict) -> ParsedEvent:
    """Validate an event. Accepts the live format and the replay-file format.

    Live format:   {"id", "type", "created_at", "data": {...}}
    Replay format: {"event", "at", "gateway", "payment_id", ...}
    """
    if "data" in payload:
        data = payload["data"]
        event_type = payload["type"]
        at = payload["created_at"]
    else:
        data = payload
        event_type = payload["event"]
        at = payload["at"]

    if event_type not in PAYMENT_EVENTS and event_type not in REFUND_EVENTS:
        raise ValueError(f"unknown event type: {event_type}")

    gateway = str(data["gateway"]).strip().lower()
    payment_id = str(data["payment_id"]).strip()
    if not gateway or not payment_id:
        raise ValueError("event needs a gateway and a payment_id")

    refund_id = data.get("refund_id")
    refund_id = str(refund_id).strip() if refund_id not in (None, "") else None
    if event_type in REFUND_EVENTS and not refund_id:
        raise ValueError("refund event needs a refund_id")

    order_id = data.get("order_id")
    order_id = str(order_id).strip() if order_id not in (None, "") else None

    amount = data.get("amount")
    amount_paise = to_paise(str(amount)) if amount not in (None, "") else None

    return ParsedEvent(
        event_type=event_type,
        gateway=gateway,
        payment_id=payment_id,
        order_id=order_id,
        refund_id=refund_id,
        amount_paise=amount_paise,
        event_time=parse_iso(at),
    )


def _as_utc(value: datetime) -> datetime:
    """Treat a naive datetime from the database as UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def apply_event(session: Session, event: ParsedEvent) -> str:
    """Update the provisional state. Returns 'applied' or 'stale'."""
    if event.event_type in PAYMENT_EVENTS:
        state = PAYMENT_EVENTS[event.event_type]
        row = session.execute(
            select(m.WebhookPaymentState).where(
                m.WebhookPaymentState.gateway == event.gateway,
                m.WebhookPaymentState.payment_id == event.payment_id,
            )
        ).scalar_one_or_none()
        if row is None:
            session.add(
                m.WebhookPaymentState(
                    gateway=event.gateway,
                    payment_id=event.payment_id,
                    order_id=event.order_id,
                    state=state,
                    amount_paise=event.amount_paise,
                    last_event_time=event.event_time,
                )
            )
            session.flush()
            return "applied"
        if event.event_time > _as_utc(row.last_event_time):
            row.state = state
            row.order_id = event.order_id or row.order_id
            row.amount_paise = event.amount_paise if event.amount_paise is not None else row.amount_paise
            row.last_event_time = event.event_time
            session.flush()
            return "applied"
        return "stale"

    state = REFUND_EVENTS[event.event_type]
    row = session.execute(
        select(m.WebhookRefundState).where(
            m.WebhookRefundState.gateway == event.gateway,
            m.WebhookRefundState.refund_id == event.refund_id,
        )
    ).scalar_one_or_none()
    if row is None:
        session.add(
            m.WebhookRefundState(
                gateway=event.gateway,
                refund_id=event.refund_id,
                payment_id=event.payment_id,
                order_id=event.order_id,
                state=state,
                amount_paise=event.amount_paise,
                last_event_time=event.event_time,
            )
        )
        session.flush()
        return "applied"
    if event.event_time > _as_utc(row.last_event_time):
        row.state = state
        row.order_id = event.order_id or row.order_id
        row.amount_paise = event.amount_paise if event.amount_paise is not None else row.amount_paise
        row.last_event_time = event.event_time
        session.flush()
        return "applied"
    return "stale"


@dataclass
class FeedResult:
    """Outcome of replaying a webhook file."""

    read: int = 0
    applied: int = 0
    stale: int = 0
    rejected: int = 0
    problems: list[str] = field(default_factory=list)


def load_feed(session: Session, path: Path) -> FeedResult:
    """Replay a .jsonl file of gateway events into the provisional state tables."""
    result = FeedResult()
    with open(path, encoding="utf-8-sig") as handle:
        for line_number, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            result.read += 1
            try:
                outcome = apply_event(session, parse_event(json.loads(line)))
            except (ValueError, KeyError, TypeError, ArithmeticError) as error:
                result.rejected += 1
                if len(result.problems) < 10:
                    result.problems.append(f"line {line_number}: {error}")
                continue
            if outcome == "applied":
                result.applied += 1
            else:
                result.stale += 1
    session.commit()
    return result
