"""Root redirects: ``/``, ``/ui`` and ``/ui/`` answer 307 to ``/ui/library``; API untouched."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

from fastapi.testclient import TestClient
from m3_fixtures import connect, m3_settings, seed_library

from vibarr.api.app import create_app


def _client(tmp_path: Path, *, seed: bool = False, **overrides: str) -> TestClient:
    settings = m3_settings(tmp_path, **overrides)
    conn = connect(settings)
    try:
        if seed:
            seed_library(conn, settings)
    finally:
        conn.close()
    return TestClient(create_app(settings))


def test_root_ui_and_ui_slash_redirect_to_the_library_page(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        for path in ("/", "/ui", "/ui/"):
            response = client.get(path, follow_redirects=False)
            assert response.status_code == 307
            assert urlparse(str(response.headers["location"])).path == "/ui/library"


def test_following_the_root_lands_on_the_library_page(tmp_path: Path) -> None:
    with _client(tmp_path, seed=True) as client:
        response = client.get("/", follow_redirects=True)
    assert response.status_code == 200
    assert str(response.url).endswith("/ui/library")
    assert 'action="/ui/library"' in response.text


def test_redirect_is_unauthenticated_and_the_target_challenges(tmp_path: Path) -> None:
    with _client(tmp_path, VIBARR_UI_PASSWORD="secret") as client:
        for path in ("/", "/ui", "/ui/"):
            redirect = client.get(path, follow_redirects=False)
            assert redirect.status_code == 307
            assert urlparse(str(redirect.headers["location"])).path == "/ui/library"
        challenged = client.get("/ui/library", follow_redirects=False)
        assert challenged.status_code == 401
        assert "Basic" in str(challenged.headers["www-authenticate"])
        allowed = client.get("/ui/library", auth=("vibarr", "secret"))
        assert allowed.status_code == 200


def test_docs_and_api_routes_are_untouched(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        assert client.get("/docs").status_code == 200
        schema = client.get("/openapi.json")
        assert schema.status_code == 200
        paths = schema.json()["paths"]
        assert "/" not in paths
        assert "/ui" not in paths
        assert "/api/health" in paths
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/queue").status_code == 401
        assert client.get("/metrics").status_code == 401
