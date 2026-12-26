"""HTTP surface: /api/health is auth-exempt; /metrics requires X-Api-Key."""

from __future__ import annotations

from fastapi.testclient import TestClient

from vibarr.api.app import create_app
from vibarr.config import Settings

TEST_API_KEY = "test-api-key"


def test_health_returns_status_version_db_and_ytdlp(settings: Settings) -> None:
    with TestClient(create_app(settings)) as client:
        response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["version"] == "0.11.0"
    assert body["db"] == "ok"
    assert isinstance(body["ytdlp"], str)
    assert body["ytdlp"]


def test_health_is_auth_exempt(settings: Settings) -> None:
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/health", headers={"X-Api-Key": "wrong"}).status_code == 200


def test_metrics_requires_the_api_key(settings: Settings) -> None:
    with TestClient(create_app(settings)) as client:
        assert client.get("/metrics").status_code == 401
        assert client.get("/metrics", headers={"X-Api-Key": "wrong"}).status_code == 401
        allowed = client.get("/metrics", headers={"X-Api-Key": TEST_API_KEY})
    assert allowed.status_code == 200
    assert "vibarr_up 1" in allowed.text


def test_metrics_answers_503_when_no_key_is_configured(settings: Settings) -> None:
    unconfigured = settings.model_copy(update={"api_key": ""})
    with TestClient(create_app(unconfigured)) as client:
        response = client.get("/metrics", headers={"X-Api-Key": "anything"})
    assert response.status_code == 503
