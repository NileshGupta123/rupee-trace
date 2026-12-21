"""HTTP endpoint that receives gateway webhooks.

Rules:
- The signature is checked on the raw body before anything is parsed. A bad
  or missing signature gets 401 and never touches payment state.
- The same X-Event-Id is processed once. A repeat returns 200 and changes nothing.
- Late and out of order events are handled by apply_event (newest event time wins).
- A valid event always gets a 2xx, so the gateway does not keep retrying it.
- The state written here is provisional. It is never proof that money arrived.
"""

import json
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models as m
from app.config import settings
from app.db import get_session
from app.security import signature_is_valid
from app.webhook_state import apply_event, parse_event

router = APIRouter()

MAX_BODY_BYTES = 64 * 1024


def _log_event(
    session: Session, event_id: str, outcome: str, signature_valid: bool, body: bytes, parsed=None
) -> bool:
    """Store one audit row. Returns False when this event id was already stored."""
    row = m.WebhookEvent(
        event_id=event_id[:64],
        event_type=parsed.event_type if parsed else None,
        gateway=parsed.gateway if parsed else None,
        payment_id=parsed.payment_id if parsed else None,
        order_id=parsed.order_id if parsed else None,
        refund_id=parsed.refund_id if parsed else None,
        amount_paise=parsed.amount_paise if parsed else None,
        event_time=parsed.event_time if parsed else None,
        signature_valid=signature_valid,
        outcome=outcome,
        raw_body=body.decode("utf-8", errors="replace"),
    )
    try:
        with session.begin_nested():
            session.add(row)
        return True
    except IntegrityError:
        return False


@router.post("/webhooks/payments")
async def receive_payment_webhook(
    request: Request,
    session: Session = Depends(get_session),
    x_event_id: Optional[str] = Header(default=None),
    x_signature: Optional[str] = Header(default=None),
):
    """Receive one signed gateway event."""
    if not settings.webhook_secret:
        # Fail closed: without a secret nothing can be verified.
        raise HTTPException(status_code=503, detail="Webhook secret is not configured.")

    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Body too large.")

    event_id = (x_event_id or "").strip()

    if not signature_is_valid(settings.webhook_secret, body, x_signature):
        if event_id:
            _log_event(session, event_id, "rejected", False, body)
            session.commit()
        raise HTTPException(status_code=401, detail="Invalid signature.")

    try:
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError("body must be a JSON object")
        event_id = event_id or str(payload.get("id") or "").strip()
        if not event_id:
            raise ValueError("missing event id")
        parsed = parse_event(payload)
    except (ValueError, KeyError, TypeError, ArithmeticError) as error:
        if event_id:
            _log_event(session, event_id, "rejected", True, body)
            session.commit()
        raise HTTPException(status_code=400, detail=f"Bad event: {error}")

    existing = session.execute(
        select(m.WebhookEvent).where(m.WebhookEvent.event_id == event_id[:64])
    ).scalar_one_or_none()
    if existing is not None and existing.outcome != "rejected":
        return {"status": "duplicate", "event_id": event_id}
    if existing is not None:
        # An earlier request with this id failed verification or was malformed. That attempt
        # must not block the genuine event, or anyone could poison event ids with forgeries.
        session.delete(existing)
        session.flush()

    outcome = apply_event(session, parsed)
    if not _log_event(session, event_id, outcome, True, body, parsed):
        # A parallel request stored the same event first.
        session.rollback()
        return {"status": "duplicate", "event_id": event_id}
    session.commit()
    return {"status": outcome, "event_id": event_id}


@router.get("/api/webhooks/stats")
def webhook_stats(session: Session = Depends(get_session)):
    """How many events arrived and what happened to them."""
    rows = session.execute(
        select(m.WebhookEvent.outcome, func.count()).group_by(m.WebhookEvent.outcome)
    ).all()
    return {
        "events_by_outcome": {outcome: count for outcome, count in rows},
        # Diagnostic only: the length of the configured secret, never the secret itself.
        "webhook_secret_length": len(settings.webhook_secret),
    }