"""Shared library vocabulary: known/obtained classification, counts, ordering and payloads."""

from __future__ import annotations

import sqlite3

import pytest

from vibarr import db, library
from vibarr.config import Settings

NOW = "2026-12-10T00:00:00Z"
PAYLOAD_KEYS = {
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


def _seed_artist(
    conn: sqlite3.Connection,
    artist_id: int = 1,
    name: str = "Artist One",
    *,
    mbid: str | None = None,
    enabled: int = 1,
) -> None:
    conn.execute(
        "INSERT INTO artist (id, mbid, name, enabled, has_track_files, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 1, ?, ?)",
        (artist_id, mbid, name, enabled, NOW, NOW),
    )


def _seed_video(
    conn: sqlite3.Connection,
    video_id: str = "aaaaaaaaaa1",
    artist_id: int = 1,
    *,
    status: str = "discovered",
    decision: str | None = None,
    path: str | None = None,
    title: str = "Artist One - Song One (Official Music Video)",
    song_title: str | None = "Song One",
    album: str | None = "Album One",
    year: int | None = 2010,
    duration_s: int | None = 212,
    quality: str | None = None,
    size_bytes: int | None = None,
) -> None:
    conn.execute(
        "INSERT INTO video (video_id, artist_id, content_type, title, song_title, album, year, "
        "duration_s, thumb_url, status, score, decision, path, size_bytes, quality, "
        "created_at, updated_at) VALUES (?, ?, 'music_video', ?, ?, ?, ?, ?, "
        "'https://i.example.test/thumb.jpg', ?, 90, ?, ?, ?, ?, ?, ?)",
        (
            video_id,
            artist_id,
            title,
            song_title,
            album,
            year,
            duration_s,
            status,
            decision,
            path,
            size_bytes,
            quality,
            NOW,
            NOW,
        ),
    )


@pytest.fixture
def conn(settings: Settings) -> sqlite3.Connection:
    db.migrate(settings.db_path)
    connection = db.connect(settings.db_path)
    yield connection
    connection.close()


def test_is_known_hides_a_rejected_candidate() -> None:
    row = {"decision": "rejected", "status": "rejected", "path": None}
    assert not library.is_known(row)


def test_is_known_keeps_a_row_with_no_decision() -> None:
    row = {"decision": None, "status": "discovered", "path": None}
    assert library.is_known(row)


def test_is_known_keeps_an_obtained_row_whatever_the_decision() -> None:
    row = {"decision": "rejected", "status": "downloaded", "path": "/musicvideos/a.mp4"}
    assert library.is_known(row)


def test_is_obtained_for_downloaded_and_unlinked_with_a_path() -> None:
    assert library.is_obtained({"status": "downloaded", "path": "/musicvideos/a.mp4"})
    assert library.is_obtained({"status": "unlinked", "path": "/musicvideos/b.mp4"})


def test_is_obtained_requires_a_non_empty_path() -> None:
    for status in ("downloaded", "unlinked"):
        for path in (None, ""):
            row = {"status": status, "path": path}
            assert not library.is_obtained(row)
            assert library.is_known(row)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("downloaded", "obtained"),
        ("unlinked", "obtained"),
        ("discovered", "pending"),
        ("queued", "pending"),
        ("downloading", "pending"),
        ("skipped", "pending"),
        ("failed", "failed"),
        ("ignored", "ignored"),
        ("rejected", "pending"),
    ],
)
def test_library_state_maps_every_status(status: str, expected: str) -> None:
    assert library.library_state(status) == expected


def test_counts_cover_known_obtained_not_obtained_failed(conn: sqlite3.Connection) -> None:
    _seed_artist(conn, 1)
    _seed_video(conn, "aaaaaaaaaa1", 1, status="downloaded", decision="auto", path="/mv/a.mp4")
    _seed_video(conn, "aaaaaaaaaa2", 1, status="unlinked", decision="auto", path="/mv/b.mp4")
    _seed_video(conn, "aaaaaaaaaa3", 1, status="discovered", decision=None)
    _seed_video(conn, "aaaaaaaaaa4", 1, status="failed", decision="auto")
    _seed_video(conn, "aaaaaaaaaa5", 1, status="rejected", decision="rejected")
    _seed_video(conn, "aaaaaaaaaa6", 1, status="downloaded", decision="rejected", path="/mv/c.mp4")
    conn.commit()
    counts = library.artist_library_counts(conn, 1)
    assert counts.as_dict() == {
        "known": 5,
        "obtained": 3,
        "not_obtained": 2,
        "failed": 1,
        "ignored": 0,
    }


def test_counts_are_zero_for_an_artist_with_no_videos(conn: sqlite3.Connection) -> None:
    _seed_artist(conn, 1)
    conn.commit()
    counts = library.artist_library_counts(conn, 1)
    assert counts.as_dict() == {
        "known": 0,
        "obtained": 0,
        "not_obtained": 0,
        "failed": 0,
        "ignored": 0,
    }
    assert library.artist_library_counts(conn, 999).as_dict() == {
        "known": 0,
        "obtained": 0,
        "not_obtained": 0,
        "failed": 0,
        "ignored": 0,
    }


def test_artist_counts_do_not_leak_between_artists(conn: sqlite3.Connection) -> None:
    _seed_artist(conn, 1, "Artist One")
    _seed_artist(conn, 2, "Artist Two")
    _seed_video(conn, "aaaaaaaaaa1", 1, status="downloaded", decision="auto", path="/mv/a.mp4")
    _seed_video(conn, "aaaaaaaaaa2", 1, status="discovered", decision=None)
    _seed_video(conn, "aaaaaaaaaa3", 2, status="failed", decision="auto")
    conn.commit()
    assert library.artist_library_counts(conn, 1).as_dict() == {
        "known": 2,
        "obtained": 1,
        "not_obtained": 1,
        "failed": 0,
        "ignored": 0,
    }
    assert library.artist_library_counts(conn, 2).as_dict() == {
        "known": 1,
        "obtained": 0,
        "not_obtained": 1,
        "failed": 1,
        "ignored": 0,
    }


def test_library_artists_returns_every_artist_ordered_case_insensitively(
    conn: sqlite3.Connection,
) -> None:
    _seed_artist(conn, 1, "gamma")
    _seed_artist(conn, 2, "Alpha", mbid="00000000-0000-0000-0000-000000000001")
    _seed_artist(conn, 3, "beta", enabled=0)
    conn.commit()
    artists = library.library_artists(conn)
    assert [artist["name"] for artist in artists] == ["Alpha", "beta", "gamma"]
    assert set(artists[0]) == {"id", "name", "mbid", "enabled", "counts"}
    assert artists[0]["mbid"] == "00000000-0000-0000-0000-000000000001"
    assert artists[1]["enabled"] is False
    assert artists[2]["counts"] == {
        "known": 0,
        "obtained": 0,
        "not_obtained": 0,
        "failed": 0,
        "ignored": 0,
    }


def test_library_artists_q_is_a_case_insensitive_substring_filter(
    conn: sqlite3.Connection,
) -> None:
    _seed_artist(conn, 1, "AdE")
    _seed_artist(conn, 2, "adele")
    _seed_artist(conn, 3, "Other")
    conn.commit()
    assert [a["name"] for a in library.library_artists(conn, q="adE")] == ["AdE", "adele"]
    assert library.library_artists(conn, q="zzz") == []
    assert len(library.library_artists(conn, q="  ")) == 3
    assert len(library.library_artists(conn, q=None)) == 3
    assert len(library.library_artists(conn, q="")) == 3


def test_library_videos_only_lists_known_rows(conn: sqlite3.Connection) -> None:
    _seed_artist(conn, 1)
    _seed_video(conn, "aaaaaaaaaa1", 1, status="discovered", decision=None)
    _seed_video(conn, "aaaaaaaaaa2", 1, status="rejected", decision="rejected")
    _seed_video(conn, "aaaaaaaaaa3", 1, status="downloaded", decision="rejected", path="/mv/c.mp4")
    conn.commit()
    ids = [row["video_id"] for row in library.library_videos(conn, 1)]
    assert ids == ["aaaaaaaaaa1", "aaaaaaaaaa3"]


def test_library_videos_order_is_year_album_title_id(conn: sqlite3.Connection) -> None:
    _seed_artist(conn, 1)
    _seed_video(conn, "aaaaaaaaaa1", 1, year=2010, album="Album B", song_title="Zed")
    _seed_video(conn, "aaaaaaaaaa2", 1, year=2010, album="Album A", song_title="Beta")
    _seed_video(conn, "aaaaaaaaaa3", 1, year=2005, album="Album Z", song_title="Alpha")
    _seed_video(conn, "aaaaaaaaaa4", 1, year=None, album="Album A", song_title="Alpha")
    _seed_video(conn, "aaaaaaaaaa5", 1, year=2010, album="Album A", song_title="Alpha")
    _seed_video(conn, "aaaaaaaaaa6", 1, year=2010, album="Album A", song_title="Alpha")
    conn.commit()
    ids = [row["video_id"] for row in library.library_videos(conn, 1)]
    assert ids == [
        "aaaaaaaaaa3",
        "aaaaaaaaaa5",
        "aaaaaaaaaa6",
        "aaaaaaaaaa2",
        "aaaaaaaaaa1",
        "aaaaaaaaaa4",
    ]


def test_library_video_payload_has_exactly_the_documented_keys(
    conn: sqlite3.Connection,
) -> None:
    _seed_artist(conn, 1)
    _seed_video(
        conn,
        "aaaaaaaaaa1",
        1,
        status="unlinked",
        decision="auto",
        path="/musicvideos/a.mp4",
        quality="1080p",
        size_bytes=123456,
    )
    _seed_video(conn, "aaaaaaaaaa2", 1, status="discovered", decision=None)
    conn.commit()
    rows = {row["video_id"]: row for row in library.library_videos(conn, 1)}
    obtained = library.library_video_payload(rows["aaaaaaaaaa1"])
    pending = library.library_video_payload(rows["aaaaaaaaaa2"])
    assert set(obtained) == PAYLOAD_KEYS
    assert obtained["obtained"] is True
    assert obtained["library_state"] == "obtained"
    assert obtained["quality"] == "1080p"
    assert obtained["size_bytes"] == 123456
    assert obtained["path"] == "/musicvideos/a.mp4"
    assert set(pending) == PAYLOAD_KEYS
    assert pending["obtained"] is False
    assert pending["library_state"] == "pending"
    assert pending["decision"] is None
    assert pending["path"] is None


def test_artist_entry_returns_none_for_an_unknown_artist(conn: sqlite3.Connection) -> None:
    assert library.artist_entry(conn, 404) is None
    _seed_artist(conn, 1, "Artist One", mbid=None)
    conn.commit()
    entry = library.artist_entry(conn, 1)
    assert entry == {"id": 1, "name": "Artist One", "mbid": None, "enabled": True}


def test_counts_include_ignored(conn: sqlite3.Connection) -> None:
    _seed_artist(conn, 1)
    _seed_video(conn, "aaaaaaaaaa1", 1, status="ignored", decision="auto")
    conn.commit()
    counts = library.artist_library_counts(conn, 1)
    assert counts.as_dict() == {
        "known": 1,
        "obtained": 0,
        "not_obtained": 1,
        "failed": 0,
        "ignored": 1,
    }
