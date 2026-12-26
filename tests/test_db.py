"""Database: full schema creation, migration idempotency, WAL, atomic writes, cleanup."""

from __future__ import annotations

import os
import time

from vibarr import db, storage
from vibarr.config import Settings

EXPECTED_TABLES = {
    "artist",
    "artist_channel",
    "track_ref",
    "candidate",
    "video",
    "job",
    "setting",
    "event",
    "schema_migrations",
}


def test_migrate_creates_every_table(settings: Settings) -> None:
    assert db.migrate(settings.db_path) == [1, 2, 3, 4, 5]
    conn = db.connect(settings.db_path)
    try:
        names = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    finally:
        conn.close()
    assert names >= EXPECTED_TABLES


def test_migrate_is_idempotent(settings: Settings) -> None:
    assert db.migrate(settings.db_path) == [1, 2, 3, 4, 5]
    assert db.migrate(settings.db_path) == []


def test_wal_is_enabled(settings: Settings) -> None:
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    finally:
        conn.close()
    assert str(mode).lower() == "wal"
    assert int(foreign_keys) == 1


def test_atomic_write_leaves_no_part_file(tmp_path: object) -> None:
    from pathlib import Path

    assert isinstance(tmp_path, Path)
    target = tmp_path / "nested" / "file.json"
    storage.atomic_write(target, '{"a": 1}')
    assert target.read_text(encoding="utf-8") == '{"a": 1}'
    assert list((tmp_path / "nested").glob("*.part")) == []
    storage.atomic_write(target, "second")
    assert target.read_text(encoding="utf-8") == "second"


def test_cleanup_removes_orphans_and_stale_staging(settings: Settings) -> None:
    album_dir = settings.music_dir / "Artist One" / "Album One"
    album_dir.mkdir(parents=True)
    orphan = album_dir / ".vibarr-abcd1234.part"
    orphan.write_bytes(b"partial")
    old = time.time() - storage.PART_MIN_AGE_S - 60
    os.utime(orphan, (old, old))
    keep = album_dir / "Artist One - Album One - 01 - Song.flac"
    keep.write_bytes(b"audio")

    staging = settings.staging_dir
    stale = staging / "aaaaaaaaaa1"
    stale.mkdir(parents=True)
    (stale / "aaaaaaaaaa1.mp4.part").write_bytes(b"partial")
    fresh = staging / "aaaaaaaaaa2"
    fresh.mkdir(parents=True)
    old = time.time() - (storage.STAGING_MAX_AGE_S + 3600)
    os.utime(stale, (old, old))

    removals = storage.cleanup_partial_files(settings)

    assert not orphan.exists()
    assert keep.exists()
    assert not stale.exists()
    assert fresh.exists()
    reasons = {removal.reason for removal in removals}
    assert {"orphan_part", "stale_staging"} <= reasons


def test_cleanup_records_file_removed_events(settings: Settings) -> None:
    db.migrate(settings.db_path)
    album_dir = settings.musicvideos_dir / "Artist One"
    album_dir.mkdir(parents=True)
    orphan = album_dir / ".vibarr-abcd1234.part"
    orphan.write_bytes(b"partial")
    old = time.time() - storage.PART_MIN_AGE_S - 60
    os.utime(orphan, (old, old))

    conn = db.connect(settings.db_path)
    try:
        storage.cleanup_partial_files(settings, conn)
        rows = conn.execute("SELECT kind, payload_json FROM event").fetchall()
    finally:
        conn.close()

    assert any(str(row[0]) == "file_removed" and "orphan_part" in str(row[1]) for row in rows)
