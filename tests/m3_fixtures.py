"""Shared fixtures for the M3 tests: a real stub binary, a temp library and seeded rows.

Everything here is invented data: artists are ``Artist One``/``Artist Two``, video ids follow
the fixture convention ``aaaaaaaaaaN``, and the music library lives under ``tmp_path``.  No
test ever reaches the network — the stub yt-dlp writes the files the engine expects, and the
autouse guard in ``conftest.py`` fails the run if a socket is opened anyway.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from vibarr import db
from vibarr.config import Settings, load_settings

NOW = "2026-12-10T00:00:00Z"
STUB_SOURCE = Path(__file__).parent / "fixtures" / "ytdlp" / "stub_ytdlp.py"
DEFAULT_TRACK_FILENAME = "Artist One - Album One - 01 - Song One.flac"


def install_stub(tmp_path: Path) -> Path:
    """Copy the hand-written stub (and its error samples) somewhere executable."""
    binary = tmp_path / "bin" / "yt-dlp"
    binary.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(STUB_SOURCE, binary)
    binary.chmod(0o755)
    patterns = STUB_SOURCE.with_name("error_patterns.json")
    shutil.copyfile(patterns, binary.parent / patterns.name)
    return binary


def mp4_bytes(*, faststart: bool = True) -> bytes:
    """A minimal MP4 box structure for tests (ftyp + moov + mdat, order chosen)."""

    def box(kind: str, payload: bytes = b"") -> bytes:
        return (8 + len(payload)).to_bytes(4, "big") + kind.encode("ascii") + payload

    ftyp = box("ftyp", b"isom\x00\x00\x02\x00isomiso2avc1mp41")
    moov = box("moov", b"\x00" * 16)
    mdat = box("mdat", b"\x00" * 64)
    return ftyp + (moov + mdat if faststart else mdat + moov)


def m3_settings(tmp_path: Path, **overrides: str) -> Settings:
    """Settings with every writable path under ``tmp_path`` and the stub as yt-dlp."""
    binary = install_stub(tmp_path)
    environ = {
        "VIBARR_DB_PATH": str(tmp_path / "config" / "vibarr.db"),
        "VIBARR_MUSIC_DIR": str(tmp_path / "music"),
        "VIBARR_MUSICVIDEOS_DIR": str(tmp_path / "musicvideos"),
        "VIBARR_API_KEY": "test-api-key",
        "VIBARR_YTDLP_BIN": str(binary),
        # These suites describe downloading without the track-match rule (VIBARR-17).
        "VIBARR_REQUIRE_TRACK_MATCH": "false",
        **overrides,
    }
    return load_settings(environ)


def connect(settings: Settings) -> sqlite3.Connection:
    """Migrated connection to the settings' database."""
    db.migrate(settings.db_path)
    return db.connect(settings.db_path)


def album_dir(settings: Settings, artist_name: str = "Artist One") -> Path:
    """The album directory an inline placement targets."""
    return settings.music_dir / artist_name / "Album One (2010)"


def seed_library(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    artist_id: int = 1,
    artist_name: str = "Artist One",
    video_id: str = "aaaaaaaaaa1",
    track_filename: str = DEFAULT_TRACK_FILENAME,
    decision: str = "approved",
    status: str = "discovered",
    with_track: bool = True,
    content_type: str = "music_video",
    song_title: str = "Song One",
    create_track_file: bool = True,
    track_path: str | None = None,
) -> str:
    """Seed one artist, one track (with its audio file) and one approved video.

    Upserts rather than ``INSERT OR REPLACE``: replacing the artist row would cascade-delete
    the videos of a previous call (the schema's ``ON DELETE CASCADE``).
    """
    conn.execute(
        "INSERT INTO artist (id, name, enabled, has_track_files, created_at, updated_at) "
        "VALUES (?, ?, 1, 1, ?, ?) ON CONFLICT(id) DO UPDATE SET name = excluded.name",
        (artist_id, artist_name, NOW, NOW),
    )
    track_ref_id: int | None = None
    if with_track:
        resolved = (
            Path(track_path) if track_path else album_dir(settings, artist_name) / track_filename
        )
        existing = conn.execute(
            "SELECT id FROM track_ref WHERE artist_id = ? AND filename = ?",
            (artist_id, track_filename),
        ).fetchone()
        if existing is None:
            cursor = conn.execute(
                "INSERT INTO track_ref (artist_id, title, title_variants, album_title, "
                "album_year, duration_ms, absolute_track_number, filename, path, created_at, "
                "updated_at) VALUES (?, ?, '[]', 'Album One', 2010, 214000, 1, ?, ?, ?, ?)",
                (artist_id, song_title, track_filename, str(resolved), NOW, NOW),
            )
            track_ref_id = int(cursor.lastrowid or 0)
        else:
            track_ref_id = int(existing["id"])
            conn.execute(
                "UPDATE track_ref SET path = ?, title = ?, updated_at = ? WHERE id = ?",
                (str(resolved), song_title, NOW, track_ref_id),
            )
        if create_track_file:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            resolved.write_bytes(b"fLaC\x00\x00\x00\x22fixture-audio")
    conn.execute(
        "INSERT INTO video (video_id, artist_id, track_ref_id, content_type, title, "
        "song_title, album, year, duration_s, channel_id, uploader, description, status, "
        "decision, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'Album One', 2010, "
        "214, 'UCFIXTURE0000000000000A11', 'Artist One', "
        "'Official video.\nDirected by Fixture Director\nhttps://example.test/x #tag', "
        "?, ?, ?, ?) ON CONFLICT(video_id) DO UPDATE SET artist_id = excluded.artist_id, "
        "track_ref_id = excluded.track_ref_id, song_title = excluded.song_title, "
        "status = excluded.status, decision = excluded.decision",
        (
            video_id,
            artist_id,
            track_ref_id,
            content_type,
            f"{artist_name} - {song_title} (Official Music Video)",
            song_title,
            status,
            decision,
            NOW,
            NOW,
        ),
    )
    conn.commit()
    return video_id


def stub_control(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mapping: dict[str, str]) -> Path:
    """Write the stub's behaviour control file and point the stub at it."""
    control = tmp_path / "stub_control.json"
    control.write_text(json.dumps(mapping), encoding="utf-8")
    monkeypatch.setenv("STUB_YTDLP_CONTROL", str(control))
    return control
