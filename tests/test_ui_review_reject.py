"""Bulk reject on the review page (VIBARR-21)."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_ui_review_navigation import V1, V2, V3, _job, _outcome, make_settings, seed
from test_ui_review_selection import _decision

from vibarr import db
from vibarr.api import routes_videos
from vibarr.api.app import create_app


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


# --- what is rejected -----------------------------------------------------------------------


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


# --- guarantees -----------------------------------------------------------------------------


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


# --- return, undo, log ----------------------------------------------------------------------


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
