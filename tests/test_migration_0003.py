"""Migration 0003: persisted Season 01 episode numbers — populated fixture, order, index."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from vibarr import db

MIGRATIONS = Path(__file__).resolve().parent.parent / "vibarr" / "migrations"
NOW = "2026-12-10T00:00:00Z"
STATUSES = (
    "discovered",
    "queued",
    "downloading",
    "downloaded",
    "unlinked",
    "failed",
    "skipped",
    "rejected",
)
OLD_COLUMNS = (
    "video_id",
    "artist_id",
    "track_ref_id",
    "match_confidence",
    "version_note",
    "content_type",
    "title",
    "song_title",
    "album",
    "year",
    "duration_s",
    "published_at",
    "views",
    "channel_id",
    "uploader",
    "thumb_url",
    "description",
    "status",
    "score",
    "signals_json",
    "decision",
    "path",
    "size_bytes",
    "quality",
    "error_class",
    "yt_dlp_version",
    "downloaded_at",
    "created_at",
    "updated_at",
    "error_message",
    "failed_at",
    "ignored_at",
    "failure_count",
)


def _migrations_0001_0002(tmp_path: Path) -> Path:
    """A migrations directory holding only the pre-0003 files (the populated fixture)."""
    directory = tmp_path / "mig"
    directory.mkdir()
    for name in ("0001_init.sql", "0002_status_error_fields.sql"):
        shutil.copyfile(MIGRATIONS / name, directory / name)
    return directory


def _seed_0002_db(db_path: Path, tmp_path: Path) -> None:
    """Seed a populated pre-0003 database: 2 artists, placed and unplaced rows."""
    assert db.migrate(db_path, migrations_dir=_migrations_0001_0002(tmp_path)) == [1, 2]
    conn = db.connect(db_path)
    try:
        for artist_id, name in ((1, "Artist One"), (2, "Artist Two")):
            conn.execute(
                "INSERT INTO artist (id, mbid, name, enabled, has_track_files, created_at, "
                "updated_at) VALUES (?, NULL, ?, 1, 1, ?, ?)",
                (artist_id, name, NOW, NOW),
            )
        rows = (
            ("aaaaaaaaaa1", 1, "downloaded", "/musicvideos/Artist One/Artist One - Song 1.mp4"),
            ("aaaaaaaaaa2", 1, "unlinked", "/musicvideos/Artist One/Artist One - Song 2.mp4"),
            ("aaaaaaaaaa3", 1, "downloaded", "/musicvideos/Artist One/Artist One - Song 3.mp4"),
            ("aaaaaaaaaa4", 1, "discovered", None),
            ("aaaaaaaaaa5", 1, "queued", None),
            ("aaaaaaaaaa6", 2, "downloaded", "/musicvideos/Artist Two/Artist Two - Song 6.mp4"),
            ("aaaaaaaaaa7", 2, "failed", "/musicvideos/Artist Two/Artist Two - Song 7.mp4"),
            ("aaaaaaaaaa8", 2, "skipped", None),
        )
        for index, (video_id, artist_id, status, path) in enumerate(rows, start=1):
            conn.execute(
                "INSERT INTO video (video_id, artist_id, content_type, title, song_title, "
                "published_at, description, status, decision, path, size_bytes, quality, "
                "error_class, yt_dlp_version, downloaded_at, created_at, updated_at, "
                "error_message, failed_at, ignored_at, failure_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    video_id,
                    artist_id,
                    "music_video",
                    f"Title {index}",
                    f"Song {index}",
                    None if index == 2 else f"2020-01-{index:02d}T00:00:00Z",
                    f"Description {index}",
                    status,
                    "auto",
                    path,
                    100000 * index if path else None,
                    "1080p" if path else None,
                    "removed" if status == "failed" else None,
                    "2026.12.06" if path else None,
                    NOW if path else None,
                    NOW,
                    NOW,
                    f"error {index}" if status == "failed" else None,
                    NOW if status == "failed" else None,
                    NOW if status == "ignored" else None,
                    1 if status == "failed" else 0,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _snapshot(conn: sqlite3.Connection) -> list[dict[str, object]]:
    return [dict(row) for row in conn.execute("SELECT * FROM video ORDER BY video_id").fetchall()]


def _numbers(conn: sqlite3.Connection) -> dict[str, object]:
    rows = conn.execute("SELECT video_id, episode_number FROM video ORDER BY video_id").fetchall()
    return {str(row["video_id"]): row["episode_number"] for row in rows}


def test_migration_0003_adds_episode_numbers_and_keeps_every_row(tmp_path: Path) -> None:
    db_path = tmp_path / "vibarr.db"
    _seed_0002_db(db_path, tmp_path)
    conn = db.connect(db_path)
    try:
        before_rows = _snapshot(conn)
    finally:
        conn.close()
    assert len(before_rows) == 8

    assert db.migrate(db_path) == [3, 4, 5]

    conn = db.connect(db_path)
    try:
        after_rows = _snapshot(conn)
        assert len(after_rows) == len(before_rows)
        for before, after in zip(before_rows, after_rows, strict=True):
            for column in OLD_COLUMNS:
                assert after[column] == before[column], (before["video_id"], column)
        numbers = _numbers(conn)
        # Placed rows of each artist are numbered 1..n in publish-date order.
        assert numbers == {
            "aaaaaaaaaa1": 1,
            "aaaaaaaaaa2": 3,
            "aaaaaaaaaa3": 2,
            "aaaaaaaaaa4": None,
            "aaaaaaaaaa5": None,
            "aaaaaaaaaa6": 1,
            "aaaaaaaaaa7": None,
            "aaaaaaaaaa8": None,
        }
        columns = {
            str(row["name"]): str(row["type"])
            for row in conn.execute("PRAGMA table_info(video)").fetchall()
        }
        assert columns["episode_number"] == "INTEGER"
    finally:
        conn.close()


def test_migration_0003_numbers_placed_rows_chronologically_nulls_last_and_tie_by_video_id(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "vibarr.db"
    assert db.migrate(db_path, migrations_dir=_migrations_0001_0002(tmp_path)) == [1, 2]
    conn = db.connect(db_path)
    try:
        for artist_id, name in ((1, "Artist One"), (2, "Artist Two")):
            conn.execute(
                "INSERT INTO artist (id, name, enabled, has_track_files, created_at, updated_at) "
                "VALUES (?, ?, 1, 1, ?, ?)",
                (artist_id, name, NOW, NOW),
            )
        rows = (
            # artist 1: two rows share a date (video_id tie-break), one NULL, one empty string
            ("aaaaaaaaaa5", 1, "2020-05-05T00:00:00Z"),
            ("aaaaaaaaaa2", 1, "2020-01-01T00:00:00Z"),
            ("aaaaaaaaaa1", 1, "2020-01-01T00:00:00Z"),
            ("aaaaaaaaaa9", 1, None),
            ("aaaaaaaaaa3", 1, ""),
            # artist 2 starts again at 1, in a different insertion order
            ("bbbbbbbbbb2", 2, "2021-03-03T00:00:00Z"),
            ("bbbbbbbbbb1", 2, "2021-01-01T00:00:00Z"),
        )
        for video_id, artist_id, published_at in rows:
            conn.execute(
                "INSERT INTO video (video_id, artist_id, content_type, title, song_title, "
                "published_at, status, path, created_at, updated_at) "
                "VALUES (?, ?, 'music_video', ?, 'Song', ?, 'downloaded', ?, ?, ?)",
                (
                    video_id,
                    artist_id,
                    f"Title {video_id}",
                    published_at,
                    f"/musicvideos/Artist/Artist - {video_id}.mp4",
                    NOW,
                    NOW,
                ),
            )
        conn.commit()
    finally:
        conn.close()

    assert db.migrate(db_path) == [3, 4, 5]

    conn = db.connect(db_path)
    try:
        assert _numbers(conn) == {
            "aaaaaaaaaa1": 1,
            "aaaaaaaaaa2": 2,
            "aaaaaaaaaa5": 3,
            "aaaaaaaaaa9": 4,
            "aaaaaaaaaa3": 5,
            "bbbbbbbbbb1": 1,
            "bbbbbbbbbb2": 2,
        }
    finally:
        conn.close()


def test_migration_0003_index_is_unique_per_artist_and_a_rerun_is_a_no_op(tmp_path: Path) -> None:
    db_path = tmp_path / "vibarr.db"
    _seed_0002_db(db_path, tmp_path)
    assert db.migrate(db_path) == [3, 4, 5]
    conn = db.connect(db_path)
    try:
        before = _numbers(conn)
        listed = {str(row["name"]) for row in conn.execute("PRAGMA index_list('video')").fetchall()}
        assert "idx_video_episode" in listed
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO video (video_id, artist_id, content_type, title, status, path, "
                "episode_number, created_at, updated_at) "
                "VALUES ('cccccccccc1', 1, 'music_video', 'Dup', 'downloaded', "
                "'/musicvideos/Artist One/dup.mp4', 1, ?, ?)",
                (NOW, NOW),
            )
        conn.execute(
            "INSERT INTO video (video_id, artist_id, content_type, title, status, path, "
            "episode_number, created_at, updated_at) "
            "VALUES ('cccccccccc2', 2, 'music_video', 'Same number other artist', 'downloaded', "
            "'/musicvideos/Artist Two/x.mp4', 2, ?, ?)",
            (NOW, NOW),
        )
        conn.execute("DELETE FROM video WHERE video_id = 'cccccccccc2'")
        conn.commit()
    finally:
        conn.close()

    assert db.migrate(db_path) == []
    conn = db.connect(db_path)
    try:
        assert _numbers(conn) == before
    finally:
        conn.close()
