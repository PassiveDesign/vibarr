"""Dry run: the exact target filename and path, per mode, with nothing written."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from m3_fixtures import album_dir, connect, m3_settings, seed_library

from vibarr import download
from vibarr.api.app import create_app
from vibarr.config import Settings

TEST_API_KEY = "test-api-key"


def dryrun_settings(tmp_path: Path, **overrides: str) -> Settings:
    environ = {"VIBARR_API_KEY": TEST_API_KEY, "VIBARR_OUTPUT_MODE": "inline", **overrides}
    return m3_settings(tmp_path, **environ)


@pytest.fixture
def library(tmp_path: Path) -> tuple[Settings, sqlite3.Connection]:
    settings = dryrun_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings)
    yield settings, conn
    conn.close()


def _snapshot(root: Path) -> list[str]:
    """Every path under ``root`` — used to prove the dry run writes nothing."""
    return sorted(str(path) for path in root.rglob("*"))


def test_dry_run_matches_the_writer_byte_for_byte(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    before = _snapshot(settings.music_dir) + _snapshot(settings.musicvideos_dir)
    entries = download.dry_run(settings, conn)
    after = _snapshot(settings.music_dir) + _snapshot(settings.musicvideos_dir)
    assert before == after, "the dry run must not touch the filesystem"

    assert len(entries) == 1
    entry = entries[0]
    assert set(entry.plans) == {"inline", "global", "symlink"}

    video = download.load_video(conn, entry.video_id)
    for mode in download.PLACEMENT_MODES:
        target = download.resolve_target(settings, video, mode_override=mode)
        plan = entry.plans[mode]
        assert plan.filename == target.filename
        assert plan.absolute_path == str(target.directory / target.filename)
        assert plan.directory == str(target.directory)


def test_inline_filename_reuses_the_track_prefix(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    entry = download.dry_run(settings, conn)[0]
    inline = entry.plans["inline"]
    assert inline.filename == "Artist One - Album One - 01 - Song One - Song One-video.mp4"
    assert inline.absolute_path == str(
        settings.music_dir
        / "Artist One"
        / "Album One (2010)"
        / "Artist One - Album One - 01 - Song One - Song One-video.mp4"
    )
    assert inline.token == "-video"


def test_global_and_symlink_plans(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    entry = download.dry_run(settings, conn)[0]
    global_plan = entry.plans["global"]
    assert global_plan.absolute_path == str(
        settings.musicvideos_dir / "Artist One" / "Artist One - Song One.mp4"
    )
    assert global_plan.filename == "Artist One - Song One.mp4"
    assert global_plan.token == ""
    symlink_plan = entry.plans["symlink"]
    assert symlink_plan.directory == str(settings.musicvideos_dir / "Artist One")
    assert symlink_plan.filename == "Artist One - Song One.mp4"
    assert symlink_plan.token == ""
    assert symlink_plan.link_path is not None
    assert symlink_plan.link_path.startswith(str(settings.music_dir / "Artist One"))
    assert Path(symlink_plan.link_path).name == (
        "Artist One - Album One - 01 - Song One - Song One-video.mp4"
    )


def test_unlinked_video_previews_the_global_fallback(tmp_path: Path) -> None:
    settings = dryrun_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings, with_track=False, track_filename="")
    entry = download.dry_run(settings, conn)[0]
    conn.close()
    inline = entry.plans["inline"]
    assert inline.unlinked is True
    assert inline.fallback_reason == "no_track"
    assert inline.absolute_path == str(
        settings.musicvideos_dir / "Artist One" / "Artist One - Song One.mp4"
    )
    assert inline.token == ""


def test_placed_videos_are_not_previewed(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    conn.execute("UPDATE video SET status = 'downloaded', path = '/placed/x.mp4'")
    conn.commit()
    assert download.dry_run(settings, conn) == ()


def test_dry_run_endpoint_is_artist_scoped(library: tuple[Settings, sqlite3.Connection]) -> None:
    settings, conn = library
    with TestClient(create_app(settings)) as client:
        assert client.post("/api/artists/1/dry-run").status_code == 401
        response = client.post("/api/artists/1/dry-run", headers={"X-Api-Key": TEST_API_KEY})
        missing = client.post("/api/artists/99/dry-run", headers={"X-Api-Key": TEST_API_KEY})
    assert response.status_code == 200
    body = response.json()
    assert body["artist_id"] == 1
    assert body["modes"] == ["inline", "global", "symlink"]
    assert len(body["videos"]) == 1
    video = body["videos"][0]
    assert video["track_match"] is True
    assert video["plans"]["inline"]["filename"].endswith("-video.mp4")
    assert video["plans"]["global"]["filename"] == "Artist One - Song One.mp4"
    assert video["plans"]["global"]["token"] == ""
    assert missing.status_code == 404
    conn.close()


def test_dry_run_page_renders(library: tuple[Settings, sqlite3.Connection]) -> None:
    settings, conn = library
    with TestClient(create_app(settings)) as client:
        response = client.get("/ui/dryrun")
    assert response.status_code == 200
    assert "Artist One - Album One - 01 - Song One - Song One-video.mp4" in response.text
    conn.close()


def test_series_profile_global_and_symlink_plans_preview_the_episode_path(tmp_path: Path) -> None:
    settings = dryrun_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    seed_library(
        conn,
        settings,
        artist_name="Adele",
        song_title="Chasing Pavements",
        track_filename="Adele - Album One - 01 - Chasing Pavements.flac",
    )
    before = _snapshot(settings.music_dir) + _snapshot(settings.musicvideos_dir)
    entry = download.dry_run(settings, conn)[0]
    after = _snapshot(settings.music_dir) + _snapshot(settings.musicvideos_dir)
    assert before == after

    episode = "Adele - S01E01 - Chasing Pavements.mp4"
    season = settings.musicvideos_dir / "Adele" / "Season 01"
    global_plan = entry.plans["global"]
    assert global_plan.absolute_path == str(season / episode)
    assert global_plan.filename == episode
    assert global_plan.token == ""

    symlink_plan = entry.plans["symlink"]
    assert symlink_plan.directory == str(season)
    assert symlink_plan.filename == episode
    assert symlink_plan.token == ""
    assert symlink_plan.link_path is not None
    assert symlink_plan.link_path == str(
        album_dir(settings, "Adele")
        / "Adele - Album One - 01 - Chasing Pavements - Chasing Pavements-video.mp4"
    )
    row = conn.execute(
        "SELECT episode_number FROM video WHERE video_id = ?", (entry.video_id,)
    ).fetchone()
    assert row is not None and row["episode_number"] is None
    conn.close()


def test_series_profile_inline_plan_is_the_unchanged_inline_name(tmp_path: Path) -> None:
    settings = dryrun_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    seed_library(
        conn,
        settings,
        artist_name="Adele",
        song_title="Chasing Pavements",
        track_filename="Adele - Album One - 01 - Chasing Pavements.flac",
    )
    entry = download.dry_run(settings, conn)[0]
    inline = entry.plans["inline"]
    assert inline.filename == (
        "Adele - Album One - 01 - Chasing Pavements - Chasing Pavements-video.mp4"
    )
    assert inline.token == "-video"
    assert inline.directory == str(album_dir(settings, "Adele"))
    conn.close()
