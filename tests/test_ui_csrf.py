"""Same-origin enforcement on UI form posts, and framing refusal."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from m3_fixtures import connect, m3_settings

from vibarr import download
from vibarr.api.app import create_app
from vibarr.config import Settings
from vibarr.ui import routes as ui_routes

PAUSE = "/ui/jobs/pause"


@contextmanager
def bare_client(settings: Settings) -> Iterator[TestClient]:
    """A client that sends no ``Origin``/``Referer`` of its own."""
    connect(settings).close()
    with TestClient(create_app(settings)) as client:
        yield client


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return m3_settings(tmp_path)


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with bare_client(settings) as test_client:
        yield test_client


def is_paused(settings: Settings) -> bool:
    conn = connect(settings)
    try:
        return download.paused(conn)
    finally:
        conn.close()


@pytest.mark.parametrize(
    "origin",
    [
        "http://evil.example",
        "null",
        "http://testserver.evil.example",
        "http://testserver:8080",
    ],
)
def test_foreign_origin_is_refused(client: TestClient, settings: Settings, origin: str) -> None:
    response = client.post(PAUSE, headers={"Origin": origin}, follow_redirects=False)
    assert response.status_code == 403
    assert not is_paused(settings)


def test_post_without_origin_or_referer_is_refused(client: TestClient) -> None:
    assert client.post(PAUSE, follow_redirects=False).status_code == 403


def test_foreign_referer_is_refused(client: TestClient) -> None:
    headers = {"Referer": "http://evil.example/page"}
    assert client.post(PAUSE, headers=headers, follow_redirects=False).status_code == 403


def test_same_origin_referer_is_accepted(client: TestClient, settings: Settings) -> None:
    headers = {"Referer": "http://testserver/ui/jobs"}
    assert client.post(PAUSE, headers=headers, follow_redirects=False).status_code == 303
    assert is_paused(settings)


@pytest.mark.parametrize("header", ["Host", "X-Forwarded-Host"])
def test_reverse_proxy_hosts_are_accepted(client: TestClient, header: str) -> None:
    headers = {"Origin": "https://vibarr.example", header: "vibarr.example"}
    assert client.post(PAUSE, headers=headers, follow_redirects=False).status_code == 303


def test_every_ui_post_route_refuses_a_foreign_origin(client: TestClient) -> None:
    paths = [
        re.sub(r"\{[^}]+\}", "1", route.path)
        for route in ui_routes.router.routes
        if isinstance(route, APIRoute) and "POST" in route.methods
    ]
    assert len(paths) >= 15
    headers = {"Origin": "http://evil.example"}
    statuses = {
        path: client.post(path, headers=headers, follow_redirects=False).status_code
        for path in paths
    }
    assert statuses == dict.fromkeys(paths, 403)


def test_foreign_origin_is_refused_even_with_the_password(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_UI_PASSWORD="ui-pass")
    with bare_client(settings) as protected:
        response = protected.post(
            PAUSE,
            headers={"Origin": "http://evil.example"},
            auth=("vibarr", "ui-pass"),
            follow_redirects=False,
        )
    assert response.status_code == 403


def test_ui_pages_deny_framing(client: TestClient) -> None:
    response = client.get("/ui/library", headers={"Origin": "http://evil.example"})
    assert response.status_code == 200
    assert response.headers["X-Frame-Options"] == "DENY"
