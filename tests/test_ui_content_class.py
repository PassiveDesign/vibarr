"""Content-class chips, the review class filter and held-row approve/reject on the UI."""

from __future__ import annotations

import sqlite3
from pathlib import Path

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
    decision: str | None,
    song_title: str,
    score: int,
    content_class: str | None,
) -> None:
    conn.execute(
        "INSERT INTO video (video_id, artist_id, content_type, title, song_title, album, year, "
        "duration_s, thumb_url, status, score, decision, content_class, created_at, updated_at) "
        "VALUES (?, ?, 'music_video', ?, ?, 'Album One', 2010, 212, "
        "'https://i.example.test/thumb.jpg', ?, ?, ?, ?, ?, ?)",
        (
            video_id,
            artist_id,
            f"Artist {artist_id} - {song_title} (Official Music Video)",
            song_title,
            status,
            score,
            decision,
            content_class,
            NOW,
            NOW,
        ),
    )


def seed(conn: sqlite3.Connection) -> None:
    _artist(conn, 1, "Artist One")
    _video(
        conn,
        "aaaaaaaaaa1",
        1,
        status="discovered",
        decision=None,
        song_title="Official Song",
        score=95,
        content_class="official_music_video",
    )
    _video(
        conn,
        "aaaaaaaaaa2",
        1,
        status="discovered",
        decision=None,
        song_title="Lyric Song",
        score=70,
        content_class="official_lyric",
    )
    _video(
        conn,
        "aaaaaaaaaa3",
        1,
        status="discovered",
        decision=None,
        song_title="Audio Song",
        score=60,
        content_class="official_audio",
    )
    _video(
        conn,
        "aaaaaaaaaa4",
        1,
        status="discovered",
        decision=None,
        song_title="Plain Song",
        score=55,
        content_class=None,
    )
    conn.commit()


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    settings = make_settings(tmp_path)
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    seed(conn)
    conn.close()
    with TestClient(create_app(settings), headers={"Origin": "http://testserver"}) as test_client:
        yield test_client


def test_review_page_renders_content_class_chips_and_filters_by_class(
    client: TestClient,
) -> None:
    page = client.get("/ui/review")
    assert page.status_code == 200
    text = page.text
    assert "aaaaaaaaaa1" in text
    assert "aaaaaaaaaa2" in text
    assert "aaaaaaaaaa3" in text
    assert "chip-official_lyric" in text
    assert "chip-official_music_video" in text
    assert text.index("aaaaaaaaaa1") < text.index("aaaaaaaaaa2")

    filtered = client.get("/ui/review", params={"class": "official_lyric"})
    assert filtered.status_code == 200
    assert "aaaaaaaaaa2" in filtered.text
    assert "aaaaaaaaaa1" not in filtered.text
    assert "aaaaaaaaaa3" not in filtered.text
    assert "(1 pending)" in filtered.text

    bogus = client.get("/ui/review", params={"class": "bogus"})
    assert bogus.status_code == 200
    assert "aaaaaaaaaa1" in bogus.text
    assert "aaaaaaaaaa2" in bogus.text
    assert "aaaaaaaaaa3" in bogus.text


def test_library_pages_and_videos_page_render_the_content_class_chip(
    client: TestClient,
) -> None:
    artist_page = client.get("/ui/library/1")
    assert artist_page.status_code == 200
    assert "chip-official_lyric" in artist_page.text
    assert 'method="post"' not in artist_page.text

    videos_page = client.get("/ui/videos")
    assert videos_page.status_code == 200
    assert "chip-official_lyric" in videos_page.text

    library_page = client.get("/ui/library")
    assert library_page.status_code == 200
    assert "chip-official_lyric" in library_page.text
    assert "1 official_lyric" in library_page.text


def test_review_page_keeps_a_held_non_video_row_approvable_and_rejectable(
    client: TestClient,
) -> None:
    response = client.post("/ui/review/aaaaaaaaaa2/approve", follow_redirects=False)
    assert response.status_code == 303
    page = client.get("/ui/review")
    assert "aaaaaaaaaa2" not in page.text
    conn = db.connect(Path(client.app.state.settings.db_path))
    try:
        row = conn.execute(
            "SELECT decision, content_class FROM video WHERE video_id = 'aaaaaaaaaa2'"
        ).fetchone()
        assert row is not None
        assert row["decision"] == "approved"
        assert row["content_class"] == "official_lyric"
    finally:
        conn.close()

    rejected = client.post("/ui/review/aaaaaaaaaa3/reject", follow_redirects=False)
    assert rejected.status_code == 303
    conn = db.connect(Path(client.app.state.settings.db_path))
    try:
        row = conn.execute(
            "SELECT decision, content_class FROM video WHERE video_id = 'aaaaaaaaaa3'"
        ).fetchone()
        assert row is not None
        assert row["decision"] == "rejected"
        assert row["content_class"] == "official_audio"
    finally:
        conn.close()
