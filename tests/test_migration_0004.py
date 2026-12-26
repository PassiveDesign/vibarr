"""Migration 0004: five nullable content-class columns on video — populated fixture, no-op rerun."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

from vibarr import db

MIGRATIONS = Path(__file__).resolve().parent.parent / "vibarr" / "migrations"
NOW = "2026-12-10T00:00:00Z"
NEW_COLUMNS = (
    "content_class",
    "content_class_source",
    "content_class_evidence",
    "probed_title",
    "probed_at",
)


def _migrations_0001_0003(tmp_path: Path) -> Path:
    """A migrations directory holding only the pre-0004 files (the v0.7.1 fixture)."""
    directory = tmp_path / "mig"
    directory.mkdir()
    for name in (
        "0001_init.sql",
        "0002_status_error_fields.sql",
        "0003_episode_numbers.sql",
    ):
        shutil.copyfile(MIGRATIONS / name, directory / name)
    return directory


def _seed_0003_db(db_path: Path, tmp_path: Path) -> None:
    """Seed a populated pre-0004 database: 2 artists and placed/unplaced/rejected rows."""
    assert db.migrate(db_path, migrations_dir=_migrations_0001_0003(tmp_path)) == [1, 2, 3]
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
            ("aaaaaaaaaa2", 1, "discovered", None),
            ("aaaaaaaaaa3", 1, "queued", None),
            ("aaaaaaaaaa4", 2, "failed", "/musicvideos/Artist Two/Artist Two - Song 4.mp4"),
            ("aaaaaaaaaa5", 2, "rejected", None),
        )
        for index, (video_id, artist_id, status, path) in enumerate(rows, start=1):
            conn.execute(
                "INSERT INTO video (video_id, artist_id, content_type, title, song_title, "
                "status, decision, path, size_bytes, quality, error_class, yt_dlp_version, "
                "downloaded_at, created_at, updated_at, error_message, failed_at, ignored_at, "
                "failure_count) "
                "VALUES (?, ?, 'music_video', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    video_id,
                    artist_id,
                    f"Title {index}",
                    f"Song {index}",
                    status,
                    "rejected" if status == "rejected" else "auto",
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
                    None,
                    1 if status == "failed" else 0,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _snapshot(conn: sqlite3.Connection) -> list[dict[str, object]]:
    return [dict(row) for row in conn.execute("SELECT * FROM video ORDER BY video_id").fetchall()]


def _columns(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {str(row["name"]): row for row in conn.execute("PRAGMA table_info(video)").fetchall()}


def test_migration_0004_adds_nullable_content_class_columns_and_keeps_every_row(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "vibarr.db"
    _seed_0003_db(db_path, tmp_path)
    conn = db.connect(db_path)
    try:
        before_rows = _snapshot(conn)
    finally:
        conn.close()
    assert len(before_rows) == 5

    assert db.migrate(db_path) == [4, 5]

    conn = db.connect(db_path)
    try:
        after_rows = _snapshot(conn)
        assert len(after_rows) == len(before_rows)
        for before, after in zip(before_rows, after_rows, strict=True):
            for column in before:
                assert after[column] == before[column], (before["video_id"], column)
        columns = _columns(conn)
        for name in NEW_COLUMNS:
            assert name in columns, name
            assert columns[name]["type"] == "TEXT", name
            assert int(columns[name]["notnull"]) == 0, name
            assert columns[name]["dflt_value"] is None, name
        for row in after_rows:
            for name in NEW_COLUMNS:
                assert row[name] is None, (row["video_id"], name)
    finally:
        conn.close()


def test_migration_0004_rerun_is_a_no_op_and_leaves_rows_unclassified(tmp_path: Path) -> None:
    db_path = tmp_path / "vibarr.db"
    _seed_0003_db(db_path, tmp_path)
    assert db.migrate(db_path) == [4, 5]
    assert db.migrate(db_path) == []

    conn = db.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO video (video_id, artist_id, content_type, title, status, created_at, "
            "updated_at) VALUES ('bbbbbbbbbb1', 1, 'music_video', 'Fresh Row', 'discovered', ?, ?)",
            (NOW, NOW),
        )
        conn.commit()
        row = conn.execute(
            "SELECT content_class, content_class_source, content_class_evidence, probed_title, "
            "probed_at FROM video WHERE video_id = 'bbbbbbbbbb1'"
        ).fetchone()
        assert row is not None
        for name in NEW_COLUMNS:
            assert row[name] is None, name
    finally:
        conn.close()
