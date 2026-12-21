"""API tests: webhook endpoint, upload, reconcile, exceptions, CSV export."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models as m
from app.config import settings
from app.db import Base, get_session
from app.main import app
from app.security import sign_body

SECRET = "test-secret"
DATA = Path(__file__).resolve().parent.parent / "data" / "2026-11"


@pytest.fixture()
def env(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def override():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_session] = override
    monkeypatch.setattr(settings, "webhook_secret", SECRET)
    monkeypatch.setattr(settings, "admin_token", "")
    yield TestClient(app), factory
    app.dependency_overrides.clear()


def event(event_id="evt_1", kind="payment.captured", at="2026-11-05T10:00:00Z", **data):
    body = {"gateway": "razorpay", "payment_id": "pay_A", "order_id": "PG100001", "amount": 100.5}
    body.update(data)
    return {"id": event_id, "type": kind, "created_at": at, "data": body}


def post(client, payload, secret=SECRET, event_id=None, raw=None):
    body = raw if raw is not None else json.dumps(payload, separators=(",", ":")).encode()
    headers = {"Content-Type": "application/json", "X-Signature": sign_body(secret, body)}
    headers["X-Event-Id"] = event_id or (payload["id"] if payload else "")
    return client.post("/webhooks/payments", content=body, headers=headers)


# ---------------------------------------------------------------- webhooks

def test_valid_event_is_applied_and_logged(env):
    client, factory = env
    response = post(client, event())
    assert response.status_code == 200
    assert response.json()["status"] == "applied"
    with factory() as session:
        state = session.execute(select(m.WebhookPaymentState)).scalar_one()
        assert state.state == "captured" and state.amount_paise == 10050
        assert session.execute(select(m.WebhookEvent)).scalar_one().outcome == "applied"


def test_forged_signature_is_rejected_and_changes_nothing(env):
    client, factory = env
    response = post(client, event("evt_forged_000001"), secret="wrong")
    assert response.status_code == 401
    with factory() as session:
        assert session.execute(select(m.WebhookPaymentState)).first() is None
        logged = session.execute(select(m.WebhookEvent)).scalar_one()
        assert logged.outcome == "rejected" and logged.signature_valid is False


def test_forged_request_cannot_block_the_genuine_event_with_the_same_id(env):
    client, factory = env
    assert post(client, event("evt_poison_01"), secret="wrong").status_code == 401
    genuine = post(client, event("evt_poison_01"))
    assert genuine.status_code == 200 and genuine.json()["status"] == "applied"
    with factory() as session:
        row = session.execute(select(m.WebhookEvent)).scalar_one()
        assert row.outcome == "applied" and row.signature_valid is True
        assert session.execute(select(m.WebhookPaymentState)).scalar_one().state == "captured"
    # The genuine event is now stored, so a repeat is a normal duplicate.
    assert post(client, event("evt_poison_01")).json()["status"] == "duplicate"


def test_missing_signature_is_rejected(env):
    client, _ = env
    response = client.post("/webhooks/payments", content=b"{}", headers={"X-Event-Id": "evt_x"})
    assert response.status_code == 401


def test_duplicate_event_id_changes_nothing(env):
    client, factory = env
    assert post(client, event()).json()["status"] == "applied"
    again = post(client, event(amount=999))
    assert again.status_code == 200 and again.json()["status"] == "duplicate"
    with factory() as session:
        assert session.execute(select(m.WebhookPaymentState)).scalar_one().amount_paise == 10050
        assert len(session.execute(select(m.WebhookEvent)).all()) == 1


def test_late_older_event_does_not_overwrite_newer_state(env):
    client, factory = env
    post(client, event("evt_new", "payment.failed", at="2026-11-05T12:00:00Z"))
    response = post(client, event("evt_old", "payment.captured", at="2026-11-05T09:00:00Z"))
    assert response.status_code == 200 and response.json()["status"] == "stale"
    with factory() as session:
        assert session.execute(select(m.WebhookPaymentState)).scalar_one().state == "failed"


def test_refund_event_needs_refund_id(env):
    client, _ = env
    response = post(client, event("evt_r", "refund.processed"))
    assert response.status_code == 400
    ok = post(client, event("evt_r2", "refund.processed", refund_id="rfnd_1"))
    assert ok.status_code == 200


def test_signed_but_malformed_event_gets_400(env):
    client, _ = env
    assert post(client, None, event_id="evt_bad", raw=b"not json").status_code == 400
    assert post(client, {"id": "evt_u", "type": "payment.unknown", "created_at": "2026-11-05T10:00:00Z",
                         "data": {"gateway": "razorpay", "payment_id": "p"}}).status_code == 400


def test_endpoint_fails_closed_without_a_secret(env, monkeypatch):
    client, _ = env
    monkeypatch.setattr(settings, "webhook_secret", "")
    assert post(client, event()).status_code == 503


def test_webhook_stats(env):
    client, _ = env
    post(client, event())
    post(client, event("evt_2"), secret="wrong")
    stats = client.get("/api/webhooks/stats").json()["events_by_outcome"]
    assert stats == {"applied": 1, "rejected": 1}


# ------------------------------------------------------- upload and results

def upload_november(client):
    files = [("files", (p.name, p.read_bytes())) for p in sorted(DATA.iterdir())
             if p.suffix in (".csv", ".jsonl")]
    return client.post("/api/periods/2026-11/upload", files=files)


def test_upload_runs_reconciliation_on_real_data(env):
    client, _ = env
    response = upload_november(client)
    assert response.status_code == 200
    body = response.json()
    assert body["exception_count"] == 50 and body["balanced"] is True
    kinds = {f["kind"] for f in body["files"]}
    assert "webhook_feed" in kinds and "unrecognised" not in kinds


def test_summary_exceptions_and_csv(env):
    client, _ = env
    upload_november(client)

    summary = client.get("/api/periods/2026-11/summary").json()
    assert summary["exception_count"] == 50
    assert summary["tieout"]["balanced"] is True and summary["tieout"]["unexplained_paise"] == 0

    listing = client.get("/api/periods/2026-11/exceptions").json()
    assert listing["count"] == 50
    assert listing["exceptions"][0]["priority"] == "HIGH"

    only = client.get("/api/periods/2026-11/exceptions", params={"issue_type": "refund_failed"}).json()
    assert only["count"] == 4

    csv_response = client.get("/api/periods/2026-11/exceptions.csv")
    lines = csv_response.text.strip().splitlines()
    assert lines[0] == "issue_type,order_id,payment_id,amount,explanation"
    assert len(lines) == 51


def test_upload_twice_gives_the_same_result(env):
    client, _ = env
    upload_november(client)
    again = upload_november(client).json()
    assert again["exception_count"] == 50


def test_unknown_period_and_bad_period(env):
    client, _ = env
    assert client.get("/api/periods/2026-11/summary").status_code == 404
    assert client.get("/api/periods/november/summary").status_code == 422
    assert client.post("/api/periods/2026-11/reconcile").status_code == 404


def test_unsupported_file_is_reported_not_crashing(env):
    client, _ = env
    response = client.post("/api/periods/2026-11/upload", files=[("files", ("notes.txt", b"hello"))])
    assert response.status_code == 200
    assert response.json()["files"][0]["kind"] == "unsupported"


def test_admin_token_protects_changes_only(env, monkeypatch):
    client, _ = env
    monkeypatch.setattr(settings, "admin_token", "letmein")
    files = [("files", ("notes.txt", b"hello"))]
    assert client.post("/api/periods/2026-11/upload", files=files).status_code == 401
    ok = client.post("/api/periods/2026-11/upload", files=files, headers={"X-Admin-Token": "letmein"})
    assert ok.status_code == 200
    assert client.get("/api/periods").status_code == 200


def test_dashboard_page_is_served(env):
    client, _ = env
    page = client.get("/")
    assert page.status_code == 200
    assert "RupeeTrace" in page.text and "text/html" in page.headers["content-type"]