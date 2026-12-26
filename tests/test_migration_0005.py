"""Migration 0005: ``track_ref.has_file`` and the candidate index, on a v0.8.1 database."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

from vibarr import db

MIGRATIONS = Path(__file__).resolve().parent.parent / "vibarr" / "migrations"
NOW = "2026-12-20T00:00:00Z"
TABLES = ("track_ref", "video", "candidate")


def _migrations_0001_0004(tmp_path: Path) -> Path:
    """A migrations directory holding only the pre-0005 files (the v0.8.1 schema)."""
    directory = tmp_path / "mig"
    directory.mkdir()
    for name in (
        "0001_init.sql",
        "0002_status_error_fields.sql",
        "0003_episode_numbers.sql",
        "0004_content_class.sql",
    ):
        shutil.copyfile(MIGRATIONS / name, directory / name)
    return directory


def _seed_v081_db(db_path: Path, tmp_path: Path) -> None:
    """Two artists, three tracks, three linked videos and their linked candidates."""
    applied = db.migrate(db_path, migrations_dir=_migrations_0001_0004(tmp_path))
    assert applied == [1, 2, 3, 4]
    conn = db.connect(db_path)
    try:
        for artist_id, name in ((1, "Artist One"), (2, "Artist Two")):
            conn.execute(
                "INSERT INTO artist (id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (artist_id, name, NOW, NOW),
            )
        for track_id, artist_id in ((11, 1), (12, 1), (13, 2)):
            conn.execute(
                "INSERT INTO track_ref (id, artist_id, lidarr_track_id, title, duration_ms, "
                "filename, path, created_at, updated_at) VALUES (?, ?, ?, ?, 200000, ?, ?, ?, ?)",
                (
                    track_id,
                    artist_id,
                    track_id * 10,
                    f"Song {track_id}",
                    f"{track_id}.flac",
                    f"/music/{artist_id}/{track_id}.flac",
                    NOW,
                    NOW,
                ),
            )
        rows = (
            ("aaaaaaaaaa1", 1, 11, "downloaded", "/musicvideos/Artist One/one.mp4"),
            ("aaaaaaaaaa2", 1, 12, "unlinked", "/musicvideos/Artist One/two.mp4"),
            ("aaaaaaaaaa3", 2, 13, "discovered", None),
        )
        for video_id, artist_id, track_id, status, path in rows:
            conn.execute(
                "INSERT INTO video (video_id, artist_id, content_type, title, status, path, "
                "track_ref_id, created_at, updated_at) "
                "VALUES (?, ?, 'music_video', ?, ?, ?, ?, ?, ?)",
                (video_id, artist_id, f"Song {track_id}", status, path, track_id, NOW, NOW),
            )
            conn.execute(
                "INSERT INTO candidate (artist_id, video_id, source, title, track_ref_id, "
                "score, signals_json, status, created_at, updated_at) "
                "VALUES (?, ?, 'search', ?, ?, 90, '{}', 'auto', ?, ?)",
                (artist_id, video_id, f"Song {track_id}", track_id, NOW, NOW),
            )
    finally:
        conn.close()


def _snapshot(conn: sqlite3.Connection, columns: dict[str, list[str]]) -> dict[str, list[tuple]]:
    return {
        table: [
            tuple(row)
            for row in conn.execute(
                f"SELECT {', '.join(columns[table])} FROM {table} ORDER BY rowid"
            )
        ]
        for table in TABLES
    }


def test_v081_database_upgrades_with_every_row_id_and_link_intact(tmp_path: Path) -> None:
    db_path = tmp_path / "vibarr.db"
    _seed_v081_db(db_path, tmp_path)
    conn = db.connect(db_path)
    columns = {
        table: [str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})")]
        for table in TABLES
    }
    before = _snapshot(conn, columns)
    conn.close()

    assert db.migrate(db_path) == [5]

    conn = db.connect(db_path)
    try:
        assert _snapshot(conn, columns) == before
        has_file = [int(row[0]) for row in conn.execute("SELECT has_file FROM track_ref")]
        assert has_file == [1, 1, 1]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()


def test_migration_0005_rerun_is_a_no_op(tmp_path: Path) -> None:
    db_path = tmp_path / "vibarr.db"
    _seed_v081_db(db_path, tmp_path)
    assert db.migrate(db_path) == [5]
    assert db.migrate(db_path) == []
