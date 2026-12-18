"""Library UI: the read-only browse pages, search, badges, auth and the nav link."""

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
    path: str | None = None,
    quality: str | None = None,
    size_bytes: int | None = None,
) -> None:
    conn.execute(
        "INSERT INTO video (video_id, artist_id, content_type, title, song_title, album, year, "
        "duration_s, thumb_url, status, score, decision, path, size_bytes, quality, "
        "created_at, updated_at) VALUES (?, ?, 'music_video', ?, ?, 'Album One', 2010, 212, "
        "'https://i.example.test/thumb.jpg', ?, 90, ?, ?, ?, ?, ?, ?)",
        (
            video_id,
            artist_id,
            f"Artist {artist_id} - {song_title} (Official Music Video)",
            song_title,
            status,
            decision,
            path,
            size_bytes,
            quality,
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
        status="downloaded",
        decision="auto",
        song_title="Obtained Song",
        path="/musicvideos/Artist One/Obtained Song.mp4",
        quality="1080p",
        size_bytes=12345,
    )
    _video(
        conn,
        "aaaaaaaaaa2",
        1,
        status="failed",
        decision="auto",
        song_title="Failed Song",
    )
    _video(
        conn,
        "aaaaaaaaaa4",
        1,
        status="rejected",
        decision="rejected",
        song_title="Rejected Song",
    )
    _video(
        conn,
        "aaaaaaaaaa3",
        2,
        status="discovered",
        decision=None,
        song_title="Pending Song",
    )
    conn.commit()


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    settings = make_settings(tmp_path)
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    seed(conn)
    conn.close()
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def test_ui_library_lists_artists_with_a_search_form(client: TestClient) -> None:
    page = client.get("/ui/library")
    assert page.status_code == 200
    assert 'action="/ui/library"' in page.text
    assert 'name="q"' in page.text
    assert "Artist One" in page.text
    assert "1 of 2 obtained" in page.text
    assert "/ui/library/1" in page.text
    assert "1 failed" in page.text
    assert "progress-bar" in page.text


def test_ui_library_search_filters_the_list(client: TestClient) -> None:
    page = client.get("/ui/library", params={"q": "One"})
    assert page.status_code == 200
    assert "Artist One" in page.text
    assert "Artist Two" not in page.text
    empty = client.get("/ui/library", params={"q": "zzz"})
    assert empty.status_code == 200
    assert "No artist matches" in empty.text
    assert "Artist One" not in empty.text


def test_ui_library_empty_state_without_artists(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings)) as empty_client:
        page = empty_client.get("/ui/library")
    assert page.status_code == 200
    assert "No artists yet" in page.text


def test_ui_library_artist_page_renders_obtained_and_not_obtained_rows(
    client: TestClient,
) -> None:
    page = client.get("/ui/library/1")
    assert page.status_code == 200
    assert "Artist One" in page.text
    assert "Obtained Song" in page.text
    assert "status on" in page.text
    assert ">Obtained<" in page.text
    assert "1080p" in page.text
    assert "/musicvideos/Artist One/Obtained Song.mp4" in page.text
    assert "Failed Song" in page.text
    assert "status off" in page.text
    assert ">Not obtained<" in page.text
    assert "failed" in page.text
    assert 'https://www.youtube.com/watch?v=aaaaaaaaaa1" rel="noreferrer"' in page.text
    assert 'method="post"' not in page.text
    pending_page = client.get("/ui/library/2")
    assert pending_page.status_code == 200
    assert "Pending Song" in pending_page.text
    assert "Not obtained" in pending_page.text
    assert "pending" in pending_page.text
    assert 'method="post"' not in pending_page.text


def test_ui_library_artist_page_hides_rejected_candidates(client: TestClient) -> None:
    page = client.get("/ui/library/1")
    assert "Rejected Song" not in page.text
    assert "aaaaaaaaaa4" not in page.text


def test_ui_library_artist_page_is_404_for_an_unknown_artist(client: TestClient) -> None:
    assert client.get("/ui/library/404").status_code == 404


def test_ui_library_requires_basic_auth_when_a_password_is_set(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, VIBARR_UI_PASSWORD="secret")
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    seed(conn)
    conn.close()
    with TestClient(create_app(settings)) as protected:
        for path in ("/ui/library", "/ui/library/1"):
            assert protected.get(path).status_code == 401
            assert protected.get(path, auth=("vibarr", "wrong")).status_code == 401
            assert protected.get(path, auth=("vibarr", "secret")).status_code == 200


def test_base_nav_has_a_library_link(client: TestClient) -> None:
    page = client.get("/ui/artists")
    assert page.status_code == 200
    assert 'href="/ui/library"' in page.text
