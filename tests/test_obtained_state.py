"""Approve, reject and relink keep a placed video obtained (audit finding M5)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest
from m3_fixtures import (
    DEFAULT_TRACK_FILENAME,
    NOW,
    album_dir,
    connect,
    m3_settings,
    seed_library,
)

from vibarr import download, library, storage
from vibarr.api import routes_videos
from vibarr.config import Settings

VIDEO_ID = "aaaaaaaaaa1"


def _place_unlinked(tmp_path: Path, mode: str) -> tuple[Settings, sqlite3.Connection, Path]:
    """Download one video without a track: it lands in the share as ``unlinked``."""
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE=mode)
    conn = connect(settings)
    seed_library(conn, settings, with_track=False)
    outcome = download.download_video(settings, conn, VIDEO_ID)
    assert outcome.path is not None
    _assert_obtained(conn, "unlinked", outcome.path)
    return settings, conn, outcome.path


def _add_track(conn: sqlite3.Connection, settings: Settings, *, with_file: bool = True) -> int:
    track = album_dir(settings) / DEFAULT_TRACK_FILENAME
    if with_file:
        track.parent.mkdir(parents=True, exist_ok=True)
        track.write_bytes(b"fLaC")
    cursor = conn.execute(
        "INSERT INTO track_ref (artist_id, title, title_variants, album_title, album_year, "
        "duration_ms, absolute_track_number, filename, path, created_at, updated_at) "
        "VALUES (1, 'Song One', '[]', 'Album One', 2010, 214000, 1, ?, ?, ?, ?)",
        (track.name, str(track), NOW, NOW),
    )
    return int(cursor.lastrowid or 0)


def _video(conn: sqlite3.Connection) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM video WHERE video_id = ?", (VIDEO_ID,)).fetchone()
    assert isinstance(row, sqlite3.Row)
    return row


def _assert_obtained(conn: sqlite3.Connection, status: str, path: Path) -> None:
    row = _video(conn)
    assert (row["status"], row["path"]) == (status, str(path))
    assert path.is_file()
    assert library.artist_library_counts(conn, 1).obtained == 1
    assert [row["video_id"] for row in library.library_videos(conn, 1)] == [VIDEO_ID]


@pytest.mark.parametrize(
    ("decide", "decision"),
    [
        pytest.param(routes_videos.approve_video, "approved", id="approve"),
        pytest.param(routes_videos.reject_video, "rejected", id="reject"),
    ],
)
def test_a_decision_keeps_a_placed_unlinked_video_obtained(
    tmp_path: Path, decide: Callable[..., dict[str, object]], decision: str
) -> None:
    _, conn, path = _place_unlinked(tmp_path, "global")
    decide(conn, VIDEO_ID)
    assert _video(conn)["decision"] == decision
    _assert_obtained(conn, "unlinked", path)
    conn.close()


@pytest.mark.parametrize(
    ("mode", "with_file"),
    [
        pytest.param("global", True, id="global"),
        pytest.param("symlink", True, id="symlink"),
        pytest.param("inline", False, id="inline-fallback"),
    ],
)
def test_relink_without_a_move_keeps_the_video_obtained(
    tmp_path: Path, mode: str, with_file: bool
) -> None:
    settings, conn, path = _place_unlinked(tmp_path, mode)
    track_id = _add_track(conn, settings, with_file=with_file)
    routes_videos.relink_video(conn, VIDEO_ID, track_id, settings=settings)
    assert _video(conn)["track_ref_id"] == track_id
    _assert_obtained(conn, "downloaded", path)
    conn.close()


def test_relink_keeps_the_video_obtained_when_the_move_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, conn, path = _place_unlinked(tmp_path, "inline")
    track_id = _add_track(conn, settings)

    def disk_full(source: Path, target: Path) -> bool:
        raise OSError("disk full")

    monkeypatch.setattr(storage, "atomic_copy", disk_full)
    with pytest.raises(OSError, match="disk full"):
        routes_videos.relink_video(conn, VIDEO_ID, track_id, settings=settings)
    _assert_obtained(conn, "downloaded", path)
    conn.close()


def test_an_unlinked_row_without_a_path_still_becomes_discovered(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings, with_track=False, status="unlinked")
    routes_videos.approve_video(conn, VIDEO_ID)
    assert _video(conn)["status"] == "discovered"

    conn.execute("UPDATE video SET status = 'unlinked' WHERE video_id = ?", (VIDEO_ID,))
    track_id = _add_track(conn, settings)
    routes_videos.relink_video(conn, VIDEO_ID, track_id, settings=settings)
    assert _video(conn)["status"] == "discovered"
    conn.close()
