"""The filtered "Approve all" and approval of a ticked selection (VIBARR-19)."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Iterator
from html import unescape
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_ui_review_navigation import V1, V2, V3, V4, V5, V7, make_settings, seed

from vibarr import db
from vibarr.api import routes_videos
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


# --- approving a list of ids ----------------------------------------------------------------


def _decision(conn: sqlite3.Connection, video_id: str) -> str | None:
    row = conn.execute("SELECT decision FROM video WHERE video_id = ?", (video_id,)).fetchone()
    return None if row["decision"] is None else str(row["decision"])


def test_a_selection_writes_one_log_event(
    client: TestClient, conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    settings = client.app.state.settings
    token = routes_videos.plan_selected_approval(settings, conn, [V1, V2]).token
    with caplog.at_level(logging.INFO, logger="vibarr.api.videos"):
        result = routes_videos.approve_selected(settings, conn, [V1, V2], token=token)
    assert result is not None
    events = [r for r in caplog.records if getattr(r, "event", None) == "bulk_approved"]
    assert len(events) == 1
    assert events[0].__dict__["approved"] == 2
    assert events[0].__dict__["selected"] == 2
    assert events[0].__dict__["actor"] == "user"


def test_a_selected_video_decided_during_the_run_is_not_overwritten(
    client: TestClient, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = client.app.state.settings
    stale = routes_videos.plan_selected_approval(settings, conn, [V1, V2])
    routes_videos.reject_video(conn, V1, actor="user")
    monkeypatch.setattr(routes_videos, "plan_selected_approval", lambda *_: stale)

    result = routes_videos.approve_selected(settings, conn, [V1, V2], token=stale.token)

    assert result is not None
    assert result.approved == 1
    assert [(item.video_id, item.reason) for item in result.skipped] == [
        (V1, routes_videos.NOT_PENDING)
    ]
    assert _decision(conn, V1) == "rejected"
    assert _decision(conn, V2) == "approved"
    assert _decision(conn, V5) is None


# --- the page and the two form routes -------------------------------------------------------

PLAN = "/ui/review/approve-selected"
CONFIRM = "/ui/review/approve-selected/confirm"
BOTH = (PLAN, CONFIRM)


def _state(conn: sqlite3.Connection) -> list[list[tuple[object, ...]]]:
    return [
        [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()]
        for table in ("candidate", "event", "job")
    ] + [[tuple(row) for row in conn.execute("SELECT * FROM video ORDER BY video_id").fetchall()]]


def _token(text: str) -> str:
    found = re.search(r'name="token" value="([0-9a-f]{64})"', text)
    assert found is not None, "no token"
    return found.group(1)


def _posted_ids(text: str) -> list[str]:
    return re.findall(r'<input type="hidden" name="video_id" value="([^"]*)"', text)


def test_each_card_has_a_checkbox_for_the_one_bulk_form(client: TestClient) -> None:
    page = client.get("/ui/review").text
    boxes = re.findall(
        r'<input type="checkbox" name="video_id" value="([^"]*)" form="bulk-form"', page
    )
    assert boxes == re.findall(r'id="video-(aaaaaaaaaa\d)"', page)
    assert len(boxes) == 5
    assert page.count('id="bulk-form"') == 1
    assert page.index('id="bulk-form"') > page.rindex("</ul>")
    depth = 0
    for tag in re.findall(r"<form\b|</form>", page):
        depth += 1 if tag == "<form" else -1
        assert depth in (0, 1)
    submit = re.search(r'<button[^>]*id="approve-selected"[^>]*>', page)
    assert submit is not None and "disabled" not in submit.group(0)


def test_a_selection_is_confirmed_before_anything_changes(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    before = _state(conn)
    page = client.post(PLAN, data={"video_id": [V1, V3]})
    assert page.status_code == 200
    assert "2 video(s) selected. 1 will be approved and 1 skipped." in page.text
    assert _posted_ids(page.text) == [V1, V3]
    assert _token(page.text)
    assert _state(conn) == before


def test_exactly_the_confirmed_videos_are_approved(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    token = _token(client.post(PLAN, data={"video_id": [V1, V2]}).text)
    report = client.post(CONFIRM, data={"video_id": [V1, V2], "token": token})
    assert report.status_code == 200
    assert "Approved 2 video(s)" in report.text
    for video_id in (V1, V2):
        row = conn.execute(
            "SELECT decided_by FROM candidate WHERE video_id = ?", (video_id,)
        ).fetchone()
        assert _decision(conn, video_id) == "approved"
        assert row["decided_by"] == "user"
    actors = [
        json.loads(row["payload_json"])["actor"]
        for row in conn.execute("SELECT payload_json FROM event").fetchall()
    ]
    assert actors == ["user", "user"]
    assert [_decision(conn, v) for v in (V3, V4, V5)] == [None, None, None]
    assert conn.execute("SELECT COUNT(*) FROM job").fetchone()[0] == 0


def test_a_ticked_video_failing_the_track_rule_is_skipped_and_reported(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    ids = [V1, V3, V4]
    token = _token(client.post(PLAN, data={"video_id": ids}).text)
    report = client.post(CONFIRM, data={"video_id": ids, "token": token}).text
    assert _decision(conn, V1) == "approved"
    for reason in ("no_track_match", "track_match_unknown"):
        assert routes_videos.SKIP_MESSAGES[reason] in unescape(report)
    assert [_decision(conn, V3), _decision(conn, V4)] == [None, None]
    client.post(f"/ui/review/{V3}/approve", data={})
    assert _decision(conn, V3) == "approved"


def test_a_changed_selection_approves_nothing_and_asks_again(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    token = _token(client.post(PLAN, data={"video_id": [V1, V2]}).text)
    routes_videos.reject_video(conn, V1, actor="user")
    again = client.post(CONFIRM, data={"video_id": [V1, V2], "token": token})
    assert again.status_code == 409
    assert "Nothing was approved" in again.text
    assert _decision(conn, V2) is None
    fresh = _token(again.text)
    assert fresh != token
    client.post(CONFIRM, data={"video_id": [V1, V2], "token": fresh})
    assert _decision(conn, V2) == "approved"
    assert _decision(conn, V1) == "rejected"


def test_a_selection_returns_to_the_same_filter_and_page(client: TestClient) -> None:
    keep = {"class": "official_lyric", "artist_id": "1", "page": "2"}
    page = client.post(PLAN, data={"video_id": [V2], **keep}).text
    for key, value in keep.items():
        assert f'name="{key}" value="{value}"' in page
    report = client.post(CONFIRM, data={"video_id": [V2], "token": _token(page), **keep}).text
    links = [unescape(href) for href in re.findall(r'href="([^"]*)"', report)]
    assert "/ui/review?class=official_lyric&artist_id=1&page=2" in links


@pytest.mark.parametrize("url", BOTH)
@pytest.mark.parametrize(
    ("bad", "code"),
    [
        ("short", 422),
        ("", 422),
        ("aaaaaaaaaa1'", 422),
        ("aaaaaaaaaa1 ", 422),
        ("zzzzzzzzzzz", 404),
    ],
)
def test_bad_ids_are_refused(
    client: TestClient, conn: sqlite3.Connection, url: str, bad: str, code: int
) -> None:
    before = _state(conn)
    token = routes_videos.plan_selected_approval(client.app.state.settings, conn, [V1]).token
    response = client.post(url, data={"video_id": [V1, bad], "token": token})
    assert response.status_code == code
    assert _state(conn) == before


@pytest.mark.parametrize("url", BOTH)
def test_an_empty_selection_changes_nothing(
    client: TestClient, conn: sqlite3.Connection, url: str
) -> None:
    before = _state(conn)
    whole_queue = _token(client.get("/ui/review/approve-all").text)
    for data in ({}, {"token": whole_queue}):
        response = client.post(url, data=data)
        assert response.status_code == 200
        assert "No video was selected" in response.text
    assert _state(conn) == before


def test_ids_no_longer_pending_are_reported_as_skipped(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    routes_videos.approve_video(conn, V1, actor="user")
    untouched = "SELECT * FROM video WHERE video_id IN (?, ?) ORDER BY video_id"
    before = [tuple(row) for row in conn.execute(untouched, (V1, V7)).fetchall()]
    ids = [V1, V7, V2]
    token = _token(client.post(PLAN, data={"video_id": ids}).text)
    report = client.post(CONFIRM, data={"video_id": ids, "token": token}).text
    assert "Approved 1 video(s)" in report
    assert f"2 × {routes_videos.SKIP_MESSAGES[routes_videos.NOT_PENDING]}" in unescape(report)
    assert "it left the review queue" in report
    assert [tuple(row) for row in conn.execute(untouched, (V1, V7)).fetchall()] == before


def test_more_ids_than_one_page_are_refused(
    client: TestClient, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ui_routes, "REVIEW_PAGE_SIZE", 1)
    before = _state(conn)
    for url in BOTH:
        assert client.post(url, data={"video_id": [V1, V2]}).status_code == 422
    assert _state(conn) == before
    repeated = client.post(PLAN, data={"video_id": [V1, V1]})
    assert "1 video(s) selected." in repeated.text
    page = client.get("/ui/review").text
    actions = re.findall(r'\saction="([^"]*)"', page)
    assert [a for a in actions if "reject" in a] == [f"/ui/review/{V1}/reject"]


@pytest.mark.parametrize("url", BOTH)
def test_selection_needs_the_same_origin_and_the_ui_password(tmp_path: Path, url: str) -> None:
    settings = make_settings(tmp_path, VIBARR_UI_PASSWORD="invented")
    db.migrate(settings.db_path)
    connection = db.connect(settings.db_path)
    seed(connection)
    before = _state(connection)
    with TestClient(create_app(settings), headers={"Origin": "http://testserver"}) as guarded:
        data = {"video_id": V1}
        foreign = guarded.post(url, data=data, headers={"Origin": "http://elsewhere.example"})
        assert foreign.status_code == 403
        assert guarded.post(url, data=data).status_code == 401
    assert _state(connection) == before
    connection.close()
