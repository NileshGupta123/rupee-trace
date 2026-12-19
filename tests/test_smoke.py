"""Smoke test: the app starts and the database answers."""

from fastapi.testclient import TestClient

from app.main import app


def test_health_endpoint_returns_ok():
    """The health endpoint should report ok."""
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"