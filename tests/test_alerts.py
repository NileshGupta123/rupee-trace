"""Telegram alert tests. No real network call is ever made."""

from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import alerts
from app.config import settings
from app.db import Base, get_session
from app.main import app
from app.reconcile import Issue

DATA = Path(__file__).resolve().parent.parent / "data" / "2026-11"
TOKEN = "123456:SECRET-TOKEN"


class FakeResponse:
    def __init__(self, status_code=200):
        self.status_code = status_code


@pytest.fixture(autouse=True)
def clean_alert_settings(monkeypatch):
    """Ignore any alert settings from the developer's .env file. Each test sets what it needs."""
    monkeypatch.setattr(settings, "telegram_bot_token", "")
    monkeypatch.setattr(settings, "telegram_chat_id", "")
    monkeypatch.setattr(settings, "ntfy_topic", "")
    monkeypatch.setattr(settings, "ntfy_server", "https://ntfy.sh")


@pytest.fixture()
def calls(monkeypatch):
    """Record every Telegram request instead of sending it."""
    recorded = []

    def fake_post(url, json=None, content=None, headers=None, timeout=None):
        recorded.append({"url": url, "json": json, "content": content})
        return FakeResponse(200)

    monkeypatch.setattr(alerts.httpx, "post", fake_post)
    return recorded


@pytest.fixture()
def client(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def override():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_session] = override
    monkeypatch.setattr(settings, "admin_token", "")
    monkeypatch.setattr(settings, "telegram_bot_token", TOKEN)
    monkeypatch.setattr(settings, "telegram_chat_id", "42")
    yield TestClient(app)
    app.dependency_overrides.clear()


def upload(client):
    files = [("files", (p.name, p.read_bytes())) for p in sorted(DATA.iterdir()) if p.suffix in (".csv", ".jsonl")]
    return client.post("/api/periods/2026-11/upload", files=files).json()


def issue(kind="DUPLICATE_PAYMENT", order="PG1", paise=10000, priority_type=None):
    return Issue(issue_type=kind, order_id=order, payment_id="", amount_paise=paise, explanation="x")


def test_first_upload_sends_one_summary(client, calls):
    result = upload(client)
    assert result["exception_count"] == 50 and result["alert"] == "sent"
    assert len(calls) == 1
    text = calls[0]["json"]["text"]
    assert "First check of 2026-11 found 50 exceptions" in text
    assert "SETTLEMENT_NOT_IN_BANK Rs 79,720.43" in text
    assert calls[0]["json"]["chat_id"] == "42"
    assert TOKEN not in text


def test_running_the_same_checks_again_sends_nothing(client, calls):
    upload(client)
    again = client.post("/api/periods/2026-11/reconcile").json()
    assert again["alert"] == "nothing_new"
    assert len(calls) == 1


def test_new_high_priority_exception_is_sent(monkeypatch, calls):
    monkeypatch.setattr(settings, "telegram_bot_token", TOKEN)
    monkeypatch.setattr(settings, "telegram_chat_id", "42")
    known = {("DUPLICATE_PAYMENT", "PG1", "")}
    now = [issue("DUPLICATE_PAYMENT", "PG1"), issue("REFUND_FAILED", "PG9", 25000)]
    assert alerts.alert_for_run("2026-11", now, known, True) == "sent"
    text = calls[0]["json"]["text"]
    assert "1 new exceptions in 2026-11" in text and "REFUND_FAILED Rs 250.00 (PG9)" in text
    assert "DUPLICATE_PAYMENT" not in text


def test_new_medium_only_exception_is_quiet(monkeypatch, calls):
    monkeypatch.setattr(settings, "telegram_bot_token", TOKEN)
    monkeypatch.setattr(settings, "telegram_chat_id", "42")
    known = {("DUPLICATE_PAYMENT", "PG1", "")}
    now = [issue("DUPLICATE_PAYMENT", "PG1"), issue("PAYMENT_AMOUNT_MISMATCH", "PG3")]
    assert alerts.alert_for_run("2026-11", now, known, True) == "nothing_new"
    assert calls == []


def test_not_configured_makes_no_request(client, calls, monkeypatch):
    monkeypatch.setattr(settings, "telegram_bot_token", "")
    result = upload(client)
    assert result["alert"] == "not_configured" and result["exception_count"] == 50
    assert calls == []


def test_telegram_failure_never_breaks_the_run(client, monkeypatch):
    def boom(url, json=None, content=None, headers=None, timeout=None):
        raise httpx.ConnectError(f"cannot reach {url}")

    monkeypatch.setattr(alerts.httpx, "post", boom)
    result = upload(client)
    assert result["exception_count"] == 50
    assert result["alert"] == "failed: ConnectError"
    assert TOKEN not in str(result)


def test_telegram_http_error_is_reported(client, monkeypatch):
    monkeypatch.setattr(alerts.httpx, "post", lambda url, json=None, content=None, headers=None, timeout=None: FakeResponse(401))
    assert upload(client)["alert"] == "failed: HTTP 401"


def test_test_endpoint_sends_a_message(client, calls):
    assert client.post("/api/alerts/test").json() == {"alert": "sent"}
    assert "test alert" in calls[0]["json"]["text"]


def test_test_endpoint_needs_the_admin_token(client, calls, monkeypatch):
    monkeypatch.setattr(settings, "admin_token", "letmein")
    assert client.post("/api/alerts/test").status_code == 401
    assert calls == []


def test_ntfy_alone_is_enough(client, calls, monkeypatch):
    monkeypatch.setattr(settings, "telegram_bot_token", "")
    monkeypatch.setattr(settings, "telegram_chat_id", "")
    monkeypatch.setattr(settings, "ntfy_topic", "secret-topic-123")
    monkeypatch.setattr(settings, "ntfy_server", "https://ntfy.example")
    result = upload(client)
    assert result["alert"] == "sent" and len(calls) == 1
    assert calls[0]["url"] == "https://ntfy.example/secret-topic-123"
    assert b"First check of 2026-11 found 50 exceptions" in calls[0]["content"]
    assert "secret-topic-123" not in str(result)


def test_both_channels_are_used_and_one_failure_is_tolerated(client, monkeypatch):
    monkeypatch.setattr(settings, "ntfy_topic", "secret-topic-123")
    seen = []

    def fake_post(url, json=None, content=None, headers=None, timeout=None):
        seen.append(url)
        return FakeResponse(500 if "telegram" in url else 200)

    monkeypatch.setattr(alerts.httpx, "post", fake_post)
    assert upload(client)["alert"] == "sent"
    assert len(seen) == 2


def test_all_channels_failing_is_reported(client, monkeypatch):
    monkeypatch.setattr(settings, "ntfy_topic", "secret-topic-123")
    monkeypatch.setattr(alerts.httpx, "post", lambda *a, **k: FakeResponse(503))
    assert upload(client)["alert"] == "failed: HTTP 503"