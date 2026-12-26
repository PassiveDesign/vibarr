"""The filtered "Approve all" and approval of a ticked selection (VIBARR-19)."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from html import unescape
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_ui_review_navigation import make_settings, seed

from vibarr import db
from vibarr.api.app import create_app
from vibarr.ui import routes as ui_routes


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    settings = make_settings(tmp_path)
    db.migrate(settings.db_path)
    connection = db.connect(settings.db_path)
    seed(connection)
    connection.close()
    with TestClient(create_app(settings), headers={"Origin": "http://testserver"}) as test_client:
        yield test_client


@pytest.fixture
def conn(client: TestClient) -> Iterator[sqlite3.Connection]:
    connection = db.connect(client.app.state.settings.db_path)
    yield connection
    connection.close()


def _cards(text: str) -> int:
    return len(re.findall(r'class="review-card"', text))


def _approve_all(text: str) -> tuple[str, str]:
    """The Approve-all button's ``(href, text)``."""
    found = re.search(r'<a class="button" href="([^"]*)">(Approve all [^<]*)</a>', text)
    assert found is not None, "no Approve all button"
    return unescape(found.group(1)), found.group(2)


# --- one filter everywhere ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("params", "count", "artist", "content_class"),
    [
        ({}, 5, "all", "all"),
        ({"artist_id": "1"}, 4, "Artist One", "all"),
        ({"artist_id": "2"}, 1, "Artist Two", "all"),
        ({"class": "official_music_video"}, 2, "all", "official_music_video"),
        ({"artist_id": "1", "class": "official_lyric"}, 2, "Artist One", "official_lyric"),
    ],
)
def test_review_counts_and_confirmation_describe_the_same_filter(
    client: TestClient, params: dict[str, str], count: int, artist: str, content_class: str
) -> None:
    page = client.get("/ui/review", params=params).text
    assert _cards(page) == count
    assert f"({count} pending)" in page
    href, label = _approve_all(page)
    assert label == f"Approve all {count}{' filtered' if params else ''}…"
    confirmation = client.get(href).text
    assert f"{count} video(s) match" in confirmation
    assert f"Filter: artist {artist}, content class {content_class}" in confirmation


def test_a_filter_without_matches_offers_no_approve_all(client: TestClient) -> None:
    page = client.get("/ui/review", params={"class": "live"}).text
    assert "(0 pending)" in page
    assert "Approve all" not in page


def test_filters_work_with_and_without_script(client: TestClient) -> None:
    page = client.get("/ui/review").text
    form = re.search(r'<form[^>]*id="review-filter".*?</form>', page, re.DOTALL)
    assert form is not None
    assert 'method="get"' in form.group(0)
    assert '<button type="submit">Filter</button>' in form.group(0)
    assert re.search(r'<span id="filter-hint"[^>]*\shidden>', form.group(0))
    assert "<script>" in page
    assert not re.search(r"<script[^>]+src=", page)
    assert "onchange=" not in page and "onclick=" not in page


def test_the_button_counts_every_page_of_the_filter(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ui_routes, "REVIEW_PAGE_SIZE", 1)
    page = client.get("/ui/review", params={"artist_id": "1"}).text
    assert _cards(page) == 1
    href, label = _approve_all(page)
    assert label == "Approve all 4 filtered…"
    assert "4 video(s) match" in client.get(href).text
