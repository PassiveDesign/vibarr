"""Migration 0002: rebuild ``video`` (allow ``ignored`` + failure/ignore fields), rows intact."""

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
)
NEW_COLUMNS = ("error_message", "failed_at", "ignored_at", "failure_count")


def _migrations_0001_only(tmp_path: Path) -> Path:
    directory = tmp_path / "mig"
    directory.mkdir()
    shutil.copyfile(MIGRATIONS / "0001_init.sql", directory / "0001_init.sql")
    return directory


def _seed_0001_db(db_path: Path, tmp_path: Path) -> None:
    assert db.migrate(db_path, migrations_dir=_migrations_0001_only(tmp_path)) == [1]
    conn = db.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO artist (id, mbid, name, enabled, has_track_files, created_at, updated_at) "
            "VALUES (1, NULL, 'Artist One', 1, 1, ?, ?)",
            (NOW, NOW),
        )
        conn.execute(
            "INSERT INTO track_ref (id, artist_id, title, title_variants, album_title, album_year, "
            "duration_ms, absolute_track_number, filename, path, created_at, updated_at) "
            "VALUES (10, 1, 'Song One', '[]', 'Album One', 2010, 214000, 1, "
            "'Artist One - Album One - 01 - Song One.flac', '/music/Artist One/Song One.flac', "
            "?, ?)",
            (NOW, NOW),
        )
        for index, status in enumerate(STATUSES, start=1):
            video_id = f"aaaaaaaaaa{index}"
            decision = {
                "discovered": None,
                "queued": "auto",
                "downloading": "auto",
                "downloaded": "auto",
                "unlinked": "approved",
                "failed": "auto",
                "skipped": "rejected",
                "rejected": "rejected",
            }[status]
            track_ref_id = 10 if index % 2 == 0 else None
            conn.execute(
                "INSERT INTO video (video_id, artist_id, track_ref_id, match_confidence, "
                "version_note, content_type, title, song_title, album, year, duration_s, "
                "published_at, views, channel_id, uploader, thumb_url, description, status, "
                "score, signals_json, decision, path, size_bytes, quality, error_class, "
                "yt_dlp_version, downloaded_at, created_at, updated_at) "
                "VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?)",
                (
                    video_id,
                    track_ref_id,
                    0.5 + index / 100,
                    f"note {index}",
                    "music_video" if index != 8 else "live",
                    f"Title {index}",
                    f"Song {index}",
                    f"Album {index}",
                    2000 + index,
                    180 + index,
                    f"2020-01-{index:02d}",
                    1000 * index,
                    f"UC{index:022d}",
                    f"Uploader {index}",
                    f"https://i.example.test/{index}.jpg",
                    f"Description {index}",
                    status,
                    50 + index,
                    f'{{"score": {50 + index}}}',
                    decision,
                    f"/musicvideos/video-{index}.mp4"
                    if status in {"downloaded", "unlinked"}
                    else None,
                    100000 * index if status in {"downloaded", "unlinked"} else None,
                    "1080p" if status in {"downloaded", "unlinked"} else None,
                    "removed" if status == "failed" else None,
                    "2026.12.06" if status in {"downloaded", "unlinked"} else None,
                    "2026-12-09T00:00:00Z" if status in {"downloaded", "unlinked"} else None,
                    f"2026-12-0{index}T00:00:00Z",
                    f"2026-12-0{index}T01:00:00Z",
                ),
            )
        conn.execute(
            "INSERT INTO candidate (artist_id, video_id, track_ref_id, title, source, views, "
            "score, signals_json, status, created_at, updated_at) "
            "VALUES (1, 'aaaaaaaaaa1', 10, 'Title 1', 'ytmusic_omv', 1000, 51, '{}', "
            "'approved', ?, ?)",
            (NOW, NOW),
        )
        conn.execute(
            "INSERT INTO event (ts, kind, artist_id, video_id, payload_json) "
            "VALUES (?, 'video_approved', 1, 'aaaaaaaaaa1', '{\"actor\": \"user\"}')",
            (NOW,),
        )
        conn.execute(
            "INSERT INTO job (type, payload_json, state, attempts, max_attempts, priority, "
            "created_at, updated_at) VALUES ('download', '{}', 'queued', 0, 3, 0, ?, ?)",
            (NOW, NOW),
        )
        conn.commit()
    finally:
        conn.close()


def _snapshot(conn: sqlite3.Connection) -> list[dict[str, object]]:
    return [dict(row) for row in conn.execute("SELECT * FROM video ORDER BY video_id").fetchall()]


def _counts(conn: sqlite3.Connection) -> dict[str, int]:
    tables = ("artist", "track_ref", "candidate", "job", "event", "setting")
    return {
        table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]) for table in tables
    }


def test_no_table_references_video_by_foreign_key(tmp_path: Path) -> None:
    db_path = tmp_path / "vibarr.db"
    db.migrate(db_path, migrations_dir=_migrations_0001_only(tmp_path))
    conn = db.connect(db_path)
    try:
        rows = conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'").fetchall()
    finally:
        conn.close()
    offending = [
        str(row["name"])
        for row in rows
        if row["sql"] is not None and "REFERENCES video(" in str(row["sql"])
    ]
    assert offending == []


def test_populated_0001_db_survives_0002(tmp_path: Path) -> None:
    db_path = tmp_path / "vibarr.db"
    _seed_0001_db(db_path, tmp_path)
    conn = db.connect(db_path)
    try:
        before_rows = _snapshot(conn)
        before_counts = _counts(conn)
    finally:
        conn.close()
    assert len(before_rows) == len(STATUSES)

    assert db.migrate(db_path) == [2, 3, 4, 5]

    conn = db.connect(db_path)
    try:
        after_rows = _snapshot(conn)
        after_counts = _counts(conn)
        assert len(after_rows) == len(before_rows)
        for before, after in zip(before_rows, after_rows, strict=True):
            for column in OLD_COLUMNS:
                assert after[column] == before[column], (before["video_id"], column)
            assert after["error_message"] is None
            assert after["failed_at"] is None
            assert after["ignored_at"] is None
            assert after["failure_count"] == 0
        assert after_counts == before_counts

        # The widened CHECK accepts 'ignored' and still rejects unknown values.
        conn.execute("UPDATE video SET status = 'ignored' WHERE video_id = 'aaaaaaaaaa1'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE video SET status = 'bogus' WHERE video_id = 'aaaaaaaaaa1'")

        index_names = {
            str(row["name"])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        assert {"idx_video_artist", "idx_video_status", "idx_video_track"} <= index_names
        listed = {str(row["name"]) for row in conn.execute("PRAGMA index_list(video)").fetchall()}
        assert {"idx_video_artist", "idx_video_status", "idx_video_track"} <= listed

        foreign_keys = {
            str(row["table"]) for row in conn.execute("PRAGMA foreign_key_list(video)").fetchall()
        }
        assert foreign_keys == {"artist", "track_ref"}

        conn.execute("DELETE FROM artist WHERE id = 1")
        remaining = int(
            conn.execute("SELECT COUNT(*) FROM video WHERE artist_id = 1").fetchone()[0]
        )
        assert remaining == 0
    finally:
        conn.close()


def test_0002_is_not_reapplied(tmp_path: Path) -> None:
    db_path = tmp_path / "vibarr.db"
    assert db.migrate(db_path) == [1, 2, 3, 4, 5]
    assert db.migrate(db_path) == []
    conn = db.connect(db_path)
    try:
        versions = {
            int(row["version"])
            for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
        }
    finally:
        conn.close()
    assert versions == {1, 2, 3, 4, 5}
