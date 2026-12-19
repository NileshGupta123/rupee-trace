"""Tests for the provisional webhook state."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app import models as m
from app.db import Base
from app.webhook_state import apply_event, parse_event


@pytest.fixture()
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db_session:
        yield db_session


def _event(kind, at, payment_id="pay_1", order_id="PG1", amount=799.2, refund_id=None):
    data = {"gateway": "razorpay", "payment_id": payment_id, "order_id": order_id, "amount": amount}
    if refund_id:
        data["refund_id"] = refund_id
    return {"id": "evt_x", "type": kind, "created_at": at, "data": data}


def test_parses_live_and_replay_formats():
    live = parse_event(_event("payment.captured", "2026-11-01T00:02:18+05:30"))
    replay = parse_event({
        "gateway": "razorpay", "event": "payment.captured", "payment_id": "pay_1",
        "order_id": "PG1", "amount": 799.2, "at": "2026-11-01T00:02:18+05:30",
    })
    assert live == replay
    assert live.amount_paise == 79920
    assert live.event_time == datetime(2026, 10, 31, 18, 32, 18, tzinfo=timezone.utc)


def test_rejects_unknown_event_and_missing_refund_id():
    with pytest.raises(ValueError):
        parse_event(_event("payment.exploded", "2026-11-01T00:02:18+05:30"))
    with pytest.raises(ValueError):
        parse_event(_event("refund.processed", "2026-11-01T00:02:18+05:30"))


def test_same_event_twice_changes_nothing(session):
    event = parse_event(_event("payment.captured", "2026-11-01T10:00:00+05:30"))
    assert apply_event(session, event) == "applied"
    assert apply_event(session, event) == "stale"
    assert len(session.scalars(select(m.WebhookPaymentState)).all()) == 1


def test_older_event_never_overwrites_newer_state(session):
    newer = parse_event(_event("payment.captured", "2026-11-01T10:00:00+05:30"))
    older = parse_event(_event("payment.failed", "2026-11-01T09:00:00+05:30"))
    assert apply_event(session, newer) == "applied"
    assert apply_event(session, older) == "stale"
    state = session.scalars(select(m.WebhookPaymentState)).one()
    assert state.state == "captured"


def test_newer_event_updates_state(session):
    first = parse_event(_event("payment.failed", "2026-11-01T09:00:00+05:30"))
    second = parse_event(_event("payment.captured", "2026-11-01T10:00:00+05:30"))
    apply_event(session, first)
    assert apply_event(session, second) == "applied"
    assert session.scalars(select(m.WebhookPaymentState)).one().state == "captured"


def test_refund_events_keep_their_own_state(session):
    processed = parse_event(_event("refund.processed", "2026-11-05T10:00:00+05:30", refund_id="rfnd_1"))
    assert apply_event(session, processed) == "applied"
    row = session.scalars(select(m.WebhookRefundState)).one()
    assert row.state == "processed"
    assert session.scalars(select(m.WebhookPaymentState)).all() == []
