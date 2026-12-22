"""Problems UI: failed and ignored views, filters, form redirects, auth and the nav link."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from vibarr import db
from vibarr.api.app import create_app
from vibarr.config import Settings, load_settings

NOW = "2026-12-10T00:00:00Z"


def make_settings(tmp_path: Path, **overrides: str) -> Settings:
    environ = {
        "VIBARR_DB_PATH": str(tmp_path / "config" / "vibarr.db"),
        "VIBARR_MUSIC_DIR": str(tmp_path / "music"),
        "VIBARR_MUSICVIDEOS_DIR": str(tmp_path / "musicvideos"),
        "VIBARR_API_KEY": "test-api-key",
        **overrides,
    }
    return load_settings(environ)


def _artist(conn: sqlite3.Connection, artist_id: int, name: str) -> None:
    conn.execute(
        "INSERT INTO artist (id, name, enabled, has_track_files, created_at, updated_at) "
        "VALUES (?, ?, 1, 1, ?, ?)",
        (artist_id, name, NOW, NOW),
    )


def _video(
    conn: sqlite3.Connection,
    video_id: str,
    artist_id: int,
    *,
    status: str,
    song_title: str,
    decision: str | None = "auto",
    album: str = "Album One",
    error_class: str | None = None,
    error_message: str | None = None,
    failed_at: str | None = None,
    ignored_at: str | None = None,
    failure_count: int = 0,
) -> None:
    conn.execute(
        "INSERT INTO video (video_id, artist_id, content_type, title, song_title, album, year, "
        "duration_s, thumb_url, status, score, decision, error_class, error_message, failed_at, "
        "ignored_at, failure_count, created_at, updated_at) VALUES (?, ?, 'music_video', ?, ?, ?, "
        "2010, 212, 'https://i.example.test/thumb.jpg', ?, 90, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            video_id,
            artist_id,
            f"Artist {artist_id} - {song_title} (Official Music Video)",
            song_title,
            album,
            status,
            decision,
            error_class,
            error_message,
            failed_at,
            ignored_at,
            failure_count,
            NOW,
            NOW,
        ),
    )


def seed(conn: sqlite3.Connection) -> None:
    _artist(conn, 1, "Artist One")
    _artist(conn, 2, "Artist Two")
    _video(
        conn,
        "aaaaaaaaaa1",
        1,
        status="failed",
        song_title="Failed Song",
        error_class="bot_check",
        error_message="confirm you are not a bot",
        failed_at=NOW,
        failure_count=2,
    )
    _video(
        conn,
        "aaaaaaaaaa2",
        1,
        status="ignored",
        song_title="Ignored Song",
        error_class="removed",
        error_message="Video unavailable",
        failed_at=NOW,
        ignored_at=NOW,
        failure_count=1,
    )
    _video(
        conn,
        "aaaaaaaaaa3",
        2,
        status="discovered",
        song_title="Pending Song",
        decision=None,
    )
    _video(
        conn,
        "aaaaaaaaaa4",
        2,
        status="failed",
        song_title="Other Failed",
        error_class="geo_blocked",
        error_message="blocked in your country",
        failed_at=NOW,
        failure_count=1,
    )
    conn.commit()


def _client(tmp_path: Path, **overrides: str) -> TestClient:
    settings = make_settings(tmp_path, **overrides)
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    seed(conn)
    conn.close()
    return TestClient(create_app(settings), headers={"Origin": "http://testserver"})


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    with _client(tmp_path) as test_client:
        yield test_client


def _conn(client: TestClient) -> sqlite3.Connection:
    return db.connect(Path(client.app.state.settings.db_path))


def test_problems_page_defaults_to_the_failed_view(client: TestClient) -> None:
    page = client.get("/ui/problems")
    assert page.status_code == 200
    assert "Failed Song" in page.text
    assert "bot_check" in page.text
    assert "confirm you are not a bot" in page.text
    assert NOW in page.text
    assert "2" in page.text
    assert 'action="/ui/problems/aaaaaaaaaa1/retry"' in page.text
    assert 'action="/ui/problems/aaaaaaaaaa1/ignore"' in page.text
    assert "Other Failed" in page.text
    assert "Ignored Song" not in page.text
    assert "Pending Song" not in page.text
    assert 'href="/ui/problems?view=ignored"' in page.text


def test_problems_page_ignored_view_lists_ignored_rows_with_retry_and_unignore(
    client: TestClient,
) -> None:
    page = client.get("/ui/problems", params={"view": "ignored"})
    assert page.status_code == 200
    assert "Ignored Song" in page.text
    assert "removed" in page.text
    assert NOW in page.text
    assert 'action="/ui/problems/aaaaaaaaaa2/retry"' in page.text
    assert 'action="/ui/problems/aaaaaaaaaa2/unignore"' in page.text
    assert "Failed Song" not in page.text


def test_problems_page_filters_by_artist_and_error_class(client: TestClient) -> None:
    page = client.get("/ui/problems", params={"artist_id": 2, "error_class": "geo_blocked"})
    assert page.status_code == 200
    assert "Other Failed" in page.text
    assert "Failed Song" not in page.text
    assert '<option value="2" selected>' in page.text
    assert '<option value="geo_blocked" selected>' in page.text


def test_problems_retry_form_queues_a_job_and_redirects_with_the_filters(
    client: TestClient,
) -> None:
    response = client.post(
        "/ui/problems/aaaaaaaaaa1/retry",
        data={"view": "failed", "artist_id": "1", "error_class": "bot_check"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    location = urlparse(str(response.headers["location"]))
    assert location.path == "/ui/problems"
    assert parse_qs(location.query) == {
        "view": ["failed"],
        "artist_id": ["1"],
        "error_class": ["bot_check"],
    }
    conn = _conn(client)
    try:
        video = conn.execute("SELECT status FROM video WHERE video_id = 'aaaaaaaaaa1'").fetchone()
        job = conn.execute("SELECT state, payload_json FROM job WHERE type = 'download'").fetchone()
    finally:
        conn.close()
    assert video is not None
    assert video["status"] == "queued"
    assert job is not None
    assert job["state"] == "queued"
    assert '"video_id": "aaaaaaaaaa1"' in str(job["payload_json"])


def test_problems_ignore_form_sets_ignored_and_redirects(client: TestClient) -> None:
    response = client.post(
        "/ui/problems/aaaaaaaaaa1/ignore",
        data={"view": "failed", "artist_id": "", "error_class": ""},
        follow_redirects=False,
    )
    assert response.status_code == 303
    location = urlparse(str(response.headers["location"]))
    assert location.path == "/ui/problems"
    assert parse_qs(location.query) == {"view": ["failed"]}
    conn = _conn(client)
    try:
        video = conn.execute(
            "SELECT status, ignored_at FROM video WHERE video_id = 'aaaaaaaaaa1'"
        ).fetchone()
    finally:
        conn.close()
    assert video is not None
    assert video["status"] == "ignored"
    assert video["ignored_at"] is not None


def test_problems_unignore_form_returns_to_discovered(client: TestClient) -> None:
    response = client.post(
        "/ui/problems/aaaaaaaaaa2/unignore",
        data={"view": "ignored", "artist_id": "", "error_class": ""},
        follow_redirects=False,
    )
    assert response.status_code == 303
    location = urlparse(str(response.headers["location"]))
    assert location.path == "/ui/problems"
    assert parse_qs(location.query) == {"view": ["ignored"]}
    conn = _conn(client)
    try:
        video = conn.execute(
            "SELECT status, ignored_at FROM video WHERE video_id = 'aaaaaaaaaa2'"
        ).fetchone()
    finally:
        conn.close()
    assert video is not None
    assert video["status"] == "discovered"
    assert video["ignored_at"] is None


def test_problems_page_requires_basic_auth_when_a_password_is_set(tmp_path: Path) -> None:
    with _client(tmp_path, VIBARR_UI_PASSWORD="secret") as protected:
        assert protected.get("/ui/problems").status_code == 401
        assert protected.get("/ui/problems", auth=("vibarr", "wrong")).status_code == 401
        assert protected.get("/ui/problems", auth=("vibarr", "secret")).status_code == 200
        assert (
            protected.post("/ui/problems/aaaaaaaaaa1/ignore", data={"view": "failed"}).status_code
            == 401
        )
        assert (
            protected.post(
                "/ui/problems/aaaaaaaaaa1/ignore",
                data={"view": "failed"},
                auth=("vibarr", "secret"),
                follow_redirects=False,
            ).status_code
            == 303
        )


def test_base_nav_has_a_problems_link(client: TestClient) -> None:
    page = client.get("/ui/artists")
    assert page.status_code == 200
    assert 'href="/ui/problems"' in page.text
