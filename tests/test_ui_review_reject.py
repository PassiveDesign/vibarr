"""Bulk reject on the review page (VIBARR-21)."""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Iterator
from html import unescape
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_ui_review_navigation import V1, V2, V3, V4, V5, V7, _job, _outcome, make_settings, seed
from test_ui_review_selection import _decision, _posted_ids, _state, _token

from vibarr import db
from vibarr.api import routes_videos
from vibarr.api.app import create_app
from vibarr.ui import routes as ui_routes

ALL = "/ui/review/reject-all"
PLAN = "/ui/review/reject-selected"
CONFIRM = "/ui/review/reject-selected/confirm"
APPROVE_ALL = "/ui/review/approve-all"
APPROVE_PLAN = "/ui/review/approve-selected"
APPROVE_CONFIRM = "/ui/review/approve-selected/confirm"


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


def _reject_all(text: str) -> tuple[str, str]:
    """The Reject-all button's ``(href, text)``."""
    found = re.search(r'<a class="button reject" href="([^"]*)">(Reject all [^<]*)</a>', text)
    assert found is not None, "no Reject all button"
    return unescape(found.group(1)), found.group(2)


def _links(text: str) -> list[str]:
    return [unescape(href) for href in re.findall(r'href="([^"]*)"', text)]


# --- the controls ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("params", "count", "artist", "content_class"),
    [
        ({}, 5, "all", "all"),
        ({"artist_id": "1"}, 4, "Artist One", "all"),
        ({"class": "official_music_video"}, 2, "all", "official_music_video"),
        ({"artist_id": "1", "class": "official_lyric"}, 2, "Artist One", "official_lyric"),
    ],
)
def test_reject_all_names_the_same_filter_and_count(
    client: TestClient, params: dict[str, str], count: int, artist: str, content_class: str
) -> None:
    page = client.get("/ui/review", params=params).text
    href, label = _reject_all(page)
    suffix = f"{count}{' filtered' if params else ''}…"
    assert label == f"Reject all {suffix}"
    assert f">Approve all {suffix}</a>" in page
    confirmation = client.get(href).text
    assert f"{count} video(s) match this filter, on all pages. {count} will be" in confirmation
    assert f"Filter: artist {artist}, content class {content_class}" in confirmation
    assert "Reject all" not in client.get("/ui/review", params={"class": "live"}).text


def test_reject_selected_shares_the_form_and_the_checkboxes(client: TestClient) -> None:
    page = client.get("/ui/review").text
    form = re.search(r'<form id="bulk-form".*?</form>', page, re.DOTALL)
    assert form is not None
    buttons = re.findall(r"<button([^>]*)>([^<]*)</button>", form.group(0))
    assert [label for _, label in buttons] == ["Approve selected", "Reject selected"]
    approve, reject = (attributes for attributes, _ in buttons)
    assert "formaction" not in approve
    assert f'formaction="{PLAN}"' in reject
    assert 'type="submit"' in reject and "disabled" not in reject


# --- confirmation ---------------------------------------------------------------------------


def test_reject_all_is_confirmed_before_anything_changes(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    before = _state(conn)
    page = client.get(ALL, params={"artist_id": "1"})
    assert page.status_code == 200
    assert "<h1>Reject all</h1>" in page.text
    assert "4 will be rejected." in page.text
    assert "Reject 4 video(s)</button>" in page.text
    assert "Each one can be approved again from" in page.text
    assert "/ui/videos?artist_id=1" in _links(page.text)
    assert _state(conn) == before


def test_reject_selected_is_confirmed_before_anything_changes(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    before = _state(conn)
    page = client.post(PLAN, data={"video_id": [V1, V3], "artist_id": "1"})
    assert page.status_code == 200
    assert "<h1>Reject selected</h1>" in page.text
    assert "Filter: artist Artist One, content class all" in page.text
    assert "2 video(s) selected. 2 will be rejected and 0 skipped." in page.text
    assert "Reject 2 video(s)</button>" in page.text
    assert "Each one can be approved again from" in page.text
    assert _posted_ids(page.text) == [V1, V3]
    assert _state(conn) == before


# --- what is rejected -----------------------------------------------------------------------


def test_reject_all_takes_every_pending_video_of_the_filter(
    client: TestClient, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ui_routes, "REVIEW_PAGE_SIZE", 1)
    token = _token(client.get(ALL, params={"artist_id": "1"}).text)
    report = client.post(ALL, data={"artist_id": "1", "token": token})
    assert report.status_code == 200
    assert "Rejected 4 video(s)" in report.text
    # V3 and V4 are the two a bulk approval skips for the track-match rule.
    assert [_decision(conn, v) for v in (V1, V2, V3, V4)] == ["rejected"] * 4
    assert _decision(conn, V5) is None


def test_bulk_reject_equals_single_reject(tmp_path: Path) -> None:
    outcomes = []
    for bulk in (False, True):
        settings = make_settings(tmp_path / str(bulk))
        db.migrate(settings.db_path)
        connection = db.connect(settings.db_path)
        seed(connection)
        _job(connection, 11, f'{{"video_id": "{V3}"}}')
        if bulk:
            token = routes_videos.plan_selected_rejection(connection, [V3]).token
            result = routes_videos.reject_selected(connection, [V3], token=token)
            assert result is not None
            assert result.rejected == 1
        else:
            routes_videos.reject_video(connection, V3)
        job = connection.execute("SELECT state FROM job WHERE id = 11").fetchone()
        outcomes.append((*_outcome(connection, V3), job["state"]))
        connection.close()
    assert outcomes[0] == outcomes[1]
    assert outcomes[0][:5] == ("rejected", "rejected", "rejected", "user", "video_rejected")
    assert outcomes[0][-1] == "cancelled"


def test_exactly_the_confirmed_selection_is_rejected(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    ids = [V1, V3, V4]
    token = _token(client.post(PLAN, data={"video_id": ids}).text)
    report = client.post(CONFIRM, data={"video_id": ids, "token": token})
    assert report.status_code == 200
    assert "Rejected 3 video(s)" in report.text
    assert [_decision(conn, v) for v in ids] == ["rejected"] * 3
    assert [_decision(conn, v) for v in (V2, V5)] == [None, None]


# --- guarantees -----------------------------------------------------------------------------


def test_a_token_confirms_only_its_own_action(client: TestClient, conn: sqlite3.Connection) -> None:
    before = _state(conn)
    # Approving skips neither video, so both actions cover the same set.
    pair = {"video_id": [V1, V2]}
    approve = _token(client.post(APPROVE_PLAN, data=pair).text)
    reject = _token(client.post(PLAN, data=pair).text)
    assert approve != reject
    assert client.post(CONFIRM, data={**pair, "token": approve}).status_code == 409
    assert client.post(APPROVE_CONFIRM, data={**pair, "token": reject}).status_code == 409

    one = {"artist_id": "2"}
    approve = _token(client.get(APPROVE_ALL, params=one).text)
    reject = _token(client.get(ALL, params=one).text)
    for url, token in ((ALL, approve), (APPROVE_ALL, reject)):
        answer = client.post(url, data={**one, "token": token}, follow_redirects=False)
        assert answer.status_code == 303
        assert answer.headers["location"] == f"{url}?artist_id=2&changed=true"
    assert _state(conn) == before


def test_a_changed_set_rejects_nothing_and_asks_again(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    pair = {"video_id": [V1, V2]}
    selected = _token(client.post(PLAN, data=pair).text)
    everything = _token(client.get(ALL).text)
    routes_videos.approve_video(conn, V1)

    again = client.post(CONFIRM, data={**pair, "token": selected})
    assert again.status_code == 409
    assert "Nothing was rejected" in again.text
    moved = client.post(ALL, data={"token": everything}, follow_redirects=False)
    assert moved.status_code == 303
    assert "Nothing was rejected" in client.get(moved.headers["location"]).text
    assert _decision(conn, V2) is None

    client.post(CONFIRM, data={**pair, "token": _token(again.text)})
    assert _decision(conn, V2) == "rejected"
    assert _decision(conn, V1) == "approved"


def test_a_video_decided_during_the_run_is_not_overwritten(
    client: TestClient, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = routes_videos.plan_selected_rejection(conn, [V1, V2])
    routes_videos.approve_video(conn, V1)
    monkeypatch.setattr(routes_videos, "plan_selected_rejection", lambda *_: stale)

    result = routes_videos.reject_selected(conn, [V1, V2], token=stale.token)

    assert result is not None
    assert result.rejected == 1
    assert [(item.video_id, item.reason) for item in result.skipped] == [
        (V1, routes_videos.NOT_PENDING)
    ]
    assert _decision(conn, V1) == "approved"
    assert _decision(conn, V2) == "rejected"


def test_ids_no_longer_pending_are_reported_as_skipped(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    routes_videos.approve_video(conn, V1)
    untouched = "SELECT * FROM video WHERE video_id IN (?, ?) ORDER BY video_id"
    before = [tuple(row) for row in conn.execute(untouched, (V1, V7)).fetchall()]
    ids = [V1, V7, V2]
    page = client.post(PLAN, data={"video_id": ids}).text
    assert "3 video(s) selected. 1 will be rejected and 2 skipped." in page
    report = client.post(CONFIRM, data={"video_id": ids, "token": _token(page)}).text
    assert "Rejected 1 video(s)" in report
    assert "2 × it left the review queue before it could be rejected" in unescape(report)
    assert f"/ui/videos?video_id={V7}" in _links(report)
    assert [tuple(row) for row in conn.execute(untouched, (V1, V7)).fetchall()] == before


@pytest.mark.parametrize("url", [PLAN, CONFIRM])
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
    token = routes_videos.plan_selected_rejection(conn, [V1]).token
    response = client.post(url, data={"video_id": [V1, bad], "token": token})
    assert response.status_code == code
    assert _state(conn) == before


def test_a_bad_filter_is_refused_before_any_write(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    before = _state(conn)
    token = routes_videos.plan_selected_rejection(conn, [V1]).token
    for bad, code in (
        ({"class": "bogus"}, 422),
        ({"artist_id": "abc"}, 422),
        ({"artist_id": "99"}, 404),
    ):
        assert client.get(ALL, params=bad).status_code == code
        for url in (ALL, PLAN, CONFIRM):
            data = {"video_id": [V1], "token": token, **bad}
            assert client.post(url, data=data).status_code == code, (url, bad)
    assert _state(conn) == before


@pytest.mark.parametrize("url", [PLAN, CONFIRM])
def test_an_empty_selection_changes_nothing(
    client: TestClient, conn: sqlite3.Connection, url: str
) -> None:
    before = _state(conn)
    for data in ({}, {"token": _token(client.get(ALL).text)}):
        response = client.post(url, data=data)
        assert response.status_code == 200
        assert "No video was selected" in response.text
    assert _state(conn) == before


def test_more_ids_than_one_page_are_refused(
    client: TestClient, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ui_routes, "REVIEW_PAGE_SIZE", 1)
    before = _state(conn)
    for url in (PLAN, CONFIRM):
        assert client.post(url, data={"video_id": [V1, V2]}).status_code == 422
    assert _state(conn) == before


@pytest.mark.parametrize("url", [ALL, PLAN, CONFIRM])
def test_bulk_reject_needs_the_same_origin_and_the_ui_password(tmp_path: Path, url: str) -> None:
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
        assert guarded.get(ALL).status_code == 401
    assert _state(connection) == before
    connection.close()


# --- return, undo, log ----------------------------------------------------------------------


def test_bulk_reject_returns_to_the_same_filter_and_page(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ui_routes, "REVIEW_PAGE_SIZE", 1)
    keep = {"class": "official_lyric", "artist_id": "1", "page": "2"}
    query = "class=official_lyric&artist_id=1&page=2"
    href, _ = _reject_all(client.get("/ui/review", params=keep).text)
    assert href == f"{ALL}?{query}"

    stale = client.post(ALL, data={**keep, "token": "0" * 64}, follow_redirects=False)
    assert stale.headers["location"] == f"{ALL}?{query}&changed=true"

    chosen = client.post(PLAN, data={"video_id": [V2], **keep}).text
    chosen_done = client.post(
        CONFIRM, data={"video_id": [V2], "token": _token(chosen), **keep}
    ).text
    whole = client.get(href).text
    whole_done = client.post(ALL, data={"token": _token(whole), **keep}).text
    assert "Rejected 1 video(s)" in chosen_done and "Rejected 1 video(s)" in whole_done
    for page in (chosen, chosen_done, whole, whole_done):
        assert f"/ui/review?{query}" in _links(page)


def test_a_bulk_rejected_video_can_be_approved_from_videos(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    token = routes_videos.plan_selected_rejection(conn, [V1]).token
    assert routes_videos.reject_selected(conn, [V1], token=token) is not None
    action = f"/ui/review/{V1}/approve"
    assert f'action="{action}"' in client.get("/ui/videos", params={"artist_id": "1"}).text
    client.post(action, data={"view": "videos"})
    row = conn.execute("SELECT status, decision FROM video WHERE video_id = ?", (V1,)).fetchone()
    assert tuple(row) == ("discovered", "approved")


def test_a_bulk_reject_writes_one_log_event(
    client: TestClient, conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    token = routes_videos.plan_bulk_rejection(conn, artist_id=1).token
    with caplog.at_level(logging.INFO, logger="vibarr.api.videos"):
        result = routes_videos.reject_pending(conn, token=token, artist_id=1)
    assert result is not None
    events = [r for r in caplog.records if getattr(r, "event", None) == "bulk_rejected"]
    assert len(events) == 1
    assert events[0].__dict__["rejected"] == 4
    assert events[0].__dict__["artist_id"] == 1
    assert events[0].__dict__["actor"] == "user"
