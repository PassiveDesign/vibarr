"""Library API: auth, shapes, counts, search, ordering, 404 and read-only behaviour."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from vibarr import db
from vibarr.api.app import create_app
from vibarr.config import Settings, load_settings

API_KEY = "test-api-key"
NOW = "2026-12-10T00:00:00Z"
ARTIST_KEYS = {"id", "name", "mbid", "enabled", "counts"}
COUNT_KEYS = {"known", "obtained", "not_obtained", "failed", "ignored"}
VIDEO_KEYS = {
    "video_id",
    "title",
    "song_title",
    "album",
    "year",
    "duration_s",
    "content_type",
    "content_class",
    "status",
    "decision",
    "thumb_url",
    "score",
    "published_at",
    "quality",
    "size_bytes",
    "path",
    "obtained",
    "library_state",
}


def make_settings(tmp_path: Path, **overrides: str) -> Settings:
    environ = {
        "VIBARR_DB_PATH": str(tmp_path / "config" / "vibarr.db"),
        "VIBARR_MUSIC_DIR": str(tmp_path / "music"),
        "VIBARR_MUSICVIDEOS_DIR": str(tmp_path / "musicvideos"),
        "VIBARR_API_KEY": API_KEY,
        **overrides,
    }
    return load_settings(environ)


def _video(
    conn: sqlite3.Connection,
    video_id: str,
    artist_id: int,
    *,
    status: str,
    decision: str | None,
    song_title: str,
    album: str = "Album One",
    year: int | None = 2010,
    path: str | None = None,
    quality: str | None = None,
    size_bytes: int | None = None,
) -> None:
    conn.execute(
        "INSERT INTO video (video_id, artist_id, content_type, title, song_title, album, year, "
        "duration_s, thumb_url, status, score, decision, path, size_bytes, quality, "
        "created_at, updated_at) VALUES (?, ?, 'music_video', ?, ?, ?, ?, 212, "
        "'https://i.example.test/thumb.jpg', ?, 90, ?, ?, ?, ?, ?, ?)",
        (
            video_id,
            artist_id,
            f"Artist {artist_id} - {song_title} (Official Music Video)",
            song_title,
            album,
            year,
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
    conn.execute(
        "INSERT INTO artist (id, name, enabled, has_track_files, created_at, updated_at) "
        "VALUES (1, 'Artist One', 1, 1, ?, ?)",
        (NOW, NOW),
    )
    conn.execute(
        "INSERT INTO artist (id, name, enabled, has_track_files, created_at, updated_at) "
        "VALUES (2, 'beta', 1, 1, ?, ?)",
        (NOW, NOW),
    )
    conn.execute(
        "INSERT INTO artist (id, name, enabled, has_track_files, created_at, updated_at) "
        "VALUES (3, 'Gamma', 0, 0, ?, ?)",
        (NOW, NOW),
    )
    _video(
        conn,
        "aaaaaaaaaa1",
        1,
        status="discovered",
        decision=None,
        song_title="Zed",
        album="Album B",
        year=2010,
    )
    _video(
        conn,
        "aaaaaaaaaa2",
        1,
        status="downloaded",
        decision="auto",
        song_title="Beta",
        album="Album A",
        year=2010,
        path="/musicvideos/1.mp4",
        quality="1080p",
        size_bytes=1000,
    )
    _video(
        conn,
        "aaaaaaaaaa3",
        1,
        status="unlinked",
        decision="auto",
        song_title="Alpha",
        album="Album Z",
        year=2005,
        path="/musicvideos/2.mp4",
    )
    _video(
        conn,
        "aaaaaaaaaa4",
        1,
        status="failed",
        decision="auto",
        song_title="Alpha",
        album="Album A",
        year=None,
    )
    _video(
        conn,
        "aaaaaaaaaa5",
        1,
        status="rejected",
        decision="rejected",
        song_title="Rejected Song",
        album="Album C",
        year=2011,
    )
    _video(
        conn,
        "aaaaaaaaaa6",
        1,
        status="downloaded",
        decision="rejected",
        song_title="Rejected But Obtained",
        album="Album C",
        year=2012,
        path="/musicvideos/3.mp4",
    )
    _video(
        conn,
        "bbbbbbbbbb1",
        2,
        status="discovered",
        decision=None,
        song_title="Other Song",
    )
    conn.commit()


def auth() -> dict[str, str]:
    return {"X-Api-Key": API_KEY}


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    settings = make_settings(tmp_path)
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    seed(conn)
    conn.close()
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def test_library_artists_require_the_api_key(client: TestClient) -> None:
    assert client.get("/api/library/artists").status_code == 401
    assert client.get("/api/library/artists", headers={"X-Api-Key": "wrong"}).status_code == 401
    assert client.get("/api/library/artists", headers=auth()).status_code == 200
    assert client.get("/api/library/artists/1").status_code == 401
    assert client.get("/api/library/artists/1", headers={"X-Api-Key": "wrong"}).status_code == 401
    assert client.get("/api/library/artists/1", headers=auth()).status_code == 200


def test_library_artists_answer_503_without_a_configured_api_key(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, VIBARR_API_KEY="")
    db.migrate(settings.db_path)
    with TestClient(create_app(settings)) as unconfigured:
        response = unconfigured.get("/api/library/artists", headers={"X-Api-Key": "anything"})
    assert response.status_code == 503


def test_library_artists_shape_and_counts(client: TestClient) -> None:
    response = client.get("/api/library/artists", headers=auth())
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"total", "artists"}
    assert body["total"] == len(body["artists"]) == 3
    assert [artist["name"] for artist in body["artists"]] == ["Artist One", "beta", "Gamma"]
    by_name = {artist["name"]: artist for artist in body["artists"]}
    for artist in body["artists"]:
        assert set(artist) == ARTIST_KEYS
        assert set(artist["counts"]) == COUNT_KEYS
    assert by_name["Artist One"]["counts"] == {
        "known": 5,
        "obtained": 3,
        "not_obtained": 2,
        "failed": 1,
        "ignored": 0,
    }
    assert by_name["beta"]["counts"] == {
        "known": 1,
        "obtained": 0,
        "not_obtained": 1,
        "failed": 0,
        "ignored": 0,
    }
    # an artist with zero known videos is still listed
    assert by_name["Gamma"]["counts"] == {
        "known": 0,
        "obtained": 0,
        "not_obtained": 0,
        "failed": 0,
        "ignored": 0,
    }


def test_library_artists_q_filters_and_reports_the_filtered_total(client: TestClient) -> None:
    body = client.get("/api/library/artists", params={"q": "ONE"}, headers=auth()).json()
    assert body["total"] == 1
    assert [artist["name"] for artist in body["artists"]] == ["Artist One"]
    empty = client.get("/api/library/artists", params={"q": "zzz"}, headers=auth()).json()
    assert empty == {"total": 0, "artists": []}
    everything = client.get("/api/library/artists", params={"q": "  "}, headers=auth()).json()
    assert everything["total"] == 3


def test_library_artist_shape_and_video_keys(client: TestClient) -> None:
    response = client.get("/api/library/artists/1", headers=auth())
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"artist", "counts", "videos"}
    assert set(body["artist"]) == {"id", "name", "mbid", "enabled"}
    assert body["artist"] == {"id": 1, "name": "Artist One", "mbid": None, "enabled": True}
    assert body["counts"] == {
        "known": 5,
        "obtained": 3,
        "not_obtained": 2,
        "failed": 1,
        "ignored": 0,
    }
    assert all(set(video) == VIDEO_KEYS for video in body["videos"])
    by_id = {video["video_id"]: video for video in body["videos"]}
    assert by_id["aaaaaaaaaa2"]["obtained"] is True
    assert by_id["aaaaaaaaaa2"]["library_state"] == "obtained"
    assert by_id["aaaaaaaaaa1"]["obtained"] is False
    assert by_id["aaaaaaaaaa1"]["library_state"] == "pending"
    assert by_id["aaaaaaaaaa4"]["library_state"] == "failed"


def test_library_artist_lists_only_known_videos(client: TestClient) -> None:
    body = client.get("/api/library/artists/1", headers=auth()).json()
    ids = [video["video_id"] for video in body["videos"]]
    assert "aaaaaaaaaa5" not in ids
    # a rejected-but-obtained row is still present
    assert "aaaaaaaaaa6" in ids


def test_library_artist_orders_videos_by_year_album_title_id(client: TestClient) -> None:
    body = client.get("/api/library/artists/1", headers=auth()).json()
    ids = [video["video_id"] for video in body["videos"]]
    assert ids == [
        "aaaaaaaaaa3",
        "aaaaaaaaaa2",
        "aaaaaaaaaa1",
        "aaaaaaaaaa6",
        "aaaaaaaaaa4",
    ]


def test_library_artist_unknown_id_is_404(client: TestClient) -> None:
    response = client.get("/api/library/artists/404", headers=auth())
    assert response.status_code == 404
    assert response.json()["detail"] == "artist not found"


def test_library_endpoints_are_read_only(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    seed(conn)
    conn.close()
    with TestClient(create_app(settings)) as read_only_client:
        before_conn = db.connect(settings.db_path)
        before = {
            table: (
                int(before_conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]),
                [
                    tuple(row)
                    for row in before_conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
                ],
            )
            for table in ("video", "artist", "event")
        }
        before_conn.close()
        assert read_only_client.get("/api/library/artists", headers=auth()).status_code == 200
        assert read_only_client.get("/api/library/artists/1", headers=auth()).status_code == 200
        after_conn = db.connect(settings.db_path)
        after = {
            table: (
                int(after_conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]),
                [
                    tuple(row)
                    for row in after_conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
                ],
            )
            for table in ("video", "artist", "event")
        }
        after_conn.close()
    assert after == before
    assert after["event"][0] == 0
