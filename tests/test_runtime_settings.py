"""Settings saved in the database, and what the track-match rule would remove (VIBARR-18 M2)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from test_track_rule import PLACED, listing, place_unmatched, run_sync

from vibarr import db, track_rule
from vibarr.config import Settings, load_settings

NOW = "2026-12-10T00:00:00Z"
#: Placed and matching; placed stray; the same, approved by a human; pending stray; placed with
#: a duration 20 s off.
A, B, C, D, E = (f"bbbbbbbbbb{n}" for n in range(1, 6))


def make_settings(tmp_path: Path, **overrides: str) -> Settings:
    """Only the paths and the API key, so no behaviour setting is locked by default."""
    environ = {
        "VIBARR_DB_PATH": str(tmp_path / "config" / "vibarr.db"),
        "VIBARR_MUSIC_DIR": str(tmp_path / "music"),
        "VIBARR_MUSICVIDEOS_DIR": str(tmp_path / "musicvideos"),
        "VIBARR_API_KEY": "test-api-key",
        **overrides,
    }
    return load_settings(environ)


def open_db(settings: Settings) -> sqlite3.Connection:
    db.migrate(settings.db_path)
    return db.connect(settings.db_path)


def add_artist(
    conn: sqlite3.Connection, artist_id: int, name: str, lidarr_id: int | None = None
) -> None:
    conn.execute(
        "INSERT INTO artist (id, name, lidarr_artist_id, enabled, has_track_files, created_at, "
        "updated_at) VALUES (?, ?, ?, 1, 1, ?, ?)",
        (artist_id, name, lidarr_id, NOW, NOW),
    )


def add_video(
    conn: sqlite3.Connection,
    video_id: str,
    title: str,
    *,
    artist_id: int = 1,
    duration_s: int | None = 214,
    path: Path | None = None,
    decision: str | None = "auto",
) -> None:
    """One video; with a ``path`` its file is really written."""
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"video " + video_id.encode())
    conn.execute(
        "INSERT INTO video (video_id, artist_id, content_type, title, song_title, duration_s, "
        "status, decision, path, size_bytes, created_at, updated_at) "
        "VALUES (?, ?, 'music_video', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            video_id,
            artist_id,
            title,
            title,
            duration_s,
            "downloaded" if path is not None else "discovered",
            decision,
            str(path) if path is not None else None,
            1000 if path is not None else None,
            NOW,
            NOW,
        ),
    )


def add_song_one(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO track_ref (id, artist_id, title, duration_ms, filename, path, created_at, "
        "updated_at) VALUES (101, 1, 'Song One', 214000, 'Song One.flac', "
        "'/music/Song One.flac', ?, ?)",
        (NOW, NOW),
    )


def share_file(settings: Settings, name: str) -> Path:
    return settings.musicvideos_dir / "Artist One" / f"{name}.mp4"


def seed_removal(conn: sqlite3.Connection, settings: Settings) -> None:
    add_artist(conn, 1, "Artist One", 11)
    add_song_one(conn)
    add_video(conn, A, "Artist One - Song One", path=share_file(settings, "a"))
    add_video(conn, B, "Artist One - Stray Bee", path=share_file(settings, "b"))
    add_video(
        conn, C, "Artist One - Stray Sea", path=share_file(settings, "c"), decision="approved"
    )
    add_video(conn, D, "Artist One - Stray Dee", decision=None)
    add_video(
        conn, E, "Artist One - Song One (Official)", duration_s=234, path=share_file(settings, "e")
    )


# --------------------------------------------------------------------------- the preview


def test_the_preview_equals_what_the_sync_does(tmp_path: Path) -> None:
    settings, conn, path = place_unmatched(tmp_path)
    conn.execute("UPDATE track_ref SET title = 'Other Song', title_variants = '[]'")
    before = [tuple(row) for row in conn.execute("SELECT * FROM video ORDER BY video_id")]
    events = conn.execute("SELECT COUNT(*) FROM event").fetchone()[0]

    preview = track_rule.preview_rule(settings, conn)

    assert [item.video_id for item in preview.deletes] == [PLACED]
    assert preview.deletes[0].file == path.relative_to(settings.musicvideos_dir).as_posix()
    assert preview.rejects == ()
    assert path.is_file()
    assert [tuple(row) for row in conn.execute("SELECT * FROM video ORDER BY video_id")] == before
    assert conn.execute("SELECT COUNT(*) FROM event").fetchone()[0] == events

    report = run_sync(settings, conn, listing(settings))

    assert report["videos_deleted"] == len(preview.deletes) == 1
    assert not path.exists()
    conn.close()


def test_the_preview_keeps_what_the_rule_keeps(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = open_db(settings)
    add_artist(conn, 1, "Artist One", 11)
    add_artist(conn, 2, "Artist Two")
    add_song_one(conn)
    add_video(conn, "human000001", "Stray", path=share_file(settings, "human"), decision="approved")
    add_video(
        conn,
        "unknown0001",
        "Artist One - Song One",
        duration_s=None,
        path=share_file(settings, "unknown"),
    )
    add_video(conn, "inline00001", "Stray", path=settings.music_dir / "Artist One" / "stray.mp4")
    shared = share_file(settings, "shared")
    add_video(conn, "shared00001", "Stray", path=shared)
    add_video(conn, "shared00002", "Artist One - Song One", path=shared)
    add_video(conn, "nolidarr001", "Stray", artist_id=2, path=share_file(settings, "other"))

    preview = track_rule.preview_rule(settings, conn)

    assert (preview.deletes, preview.rejects, preview.files_kept) == ((), (), 2)
    conn.close()
