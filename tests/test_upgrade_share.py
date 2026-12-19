"""upgrade-share: move, rename, DB path/numbers, series sidecars, collision, idempotency."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from xml.etree import ElementTree

import pytest
from m3_fixtures import NOW, connect, m3_settings, mp4_bytes, seed_library

from vibarr import cli, naming, upgrade
from vibarr.config import Settings

SIDECAR_SUFFIXES = (".nfo", ".jpg", "-fanart.jpg", "-thumb.jpg", ".description", ".info.json")


def _sidecars(folder: Path, stem: str) -> dict[str, Path]:
    return {suffix: folder / f"{stem}{suffix}" for suffix in SIDECAR_SUFFIXES}


def _seed_share(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    video_id: str = "aaaaaaaaaa1",
    artist_id: int = 1,
    artist_name: str = "Artist One",
    song: str = "Song One",
    content_type: str = "music_video",
    path: Path | None = None,
    media: bytes | None = None,
    create_file: bool = True,
    with_sidecars: bool = False,
    episode_number: int | None = None,
    status: str = "downloaded",
) -> Path:
    """Seed one obtained v0.6-style row at ``<Artist>/<Artist> - <Song>.mp4``."""
    seed_library(
        conn,
        settings,
        artist_id=artist_id,
        artist_name=artist_name,
        video_id=video_id,
        song_title=song,
        track_filename=f"{artist_name} - Album One - 01 - {song}.flac",
        content_type=content_type,
        status=status,
        decision="auto",
    )
    if path is None:
        folder = settings.musicvideos_dir / artist_name
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / naming.global_filename(artist_name, song, content_type)  # type: ignore[arg-type]
    else:
        target = path
    if create_file:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(media if media is not None else mp4_bytes())
        if with_sidecars:
            for suffix, sidecar in _sidecars(target.parent, target.stem).items():
                sidecar.write_bytes(f"sidecar{suffix}".encode())
    conn.execute(
        "UPDATE video SET path = ?, status = ?, published_at = ?, downloaded_at = ?, "
        "quality = ?, episode_number = ? WHERE video_id = ?",
        (str(target), status, NOW, NOW, "1080p", episode_number, video_id),
    )
    conn.commit()
    return target


def _db_path(conn: sqlite3.Connection, video_id: str) -> str:
    row = conn.execute("SELECT path FROM video WHERE video_id = ?", (video_id,)).fetchone()
    assert row is not None
    return str(row["path"])


def _episode_number(conn: sqlite3.Connection, video_id: str) -> int | None:
    row = conn.execute(
        "SELECT episode_number FROM video WHERE video_id = ?", (video_id,)
    ).fetchone()
    assert row is not None
    value = row["episode_number"]
    return int(value) if value is not None else None


def test_upgrade_share_moves_and_renames_into_the_season_layout_and_updates_the_db(
    tmp_path: Path,
) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    old = _seed_share(conn, settings, with_sidecars=True)
    old_sidecar_bytes = {
        suffix: path.read_bytes() for suffix, path in _sidecars(old.parent, old.stem).items()
    }

    report = upgrade.upgrade_share(settings, conn)
    assert list(report.as_dict()) == [
        "checked",
        "moved",
        "unchanged",
        "missing",
        "outside",
        "conflicts",
        "sidecars_removed",
    ]
    assert report.as_dict() == {
        "checked": 1,
        "moved": 1,
        "unchanged": 0,
        "missing": 0,
        "outside": 0,
        "conflicts": 0,
        "sidecars_removed": 4,
    }

    new = (
        settings.musicvideos_dir / "Artist One" / "Season 01" / "Artist One - S01E01 - Song One.mp4"
    )
    assert new.is_file()
    assert new.read_bytes() == mp4_bytes()
    assert not old.exists()
    assert _db_path(conn, "aaaaaaaaaa1") == str(new)
    assert _episode_number(conn, "aaaaaaaaaa1") == 1
    for suffix in (".nfo", ".jpg", "-fanart.jpg", "-thumb.jpg"):
        assert not (old.parent / f"{old.stem}{suffix}").exists()
    for suffix in (".description", ".info.json"):
        moved = new.parent / f"{new.stem}{suffix}"
        assert moved.is_file()
        assert moved.read_bytes() == old_sidecar_bytes[suffix]
    conn.close()


def test_upgrade_share_writes_tvshow_nfo_episode_nfo_and_artwork(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    old = _seed_share(conn, settings, with_sidecars=True)
    old_art_bytes = (old.parent / f"{old.stem}.jpg").read_bytes()
    (old.parent / f"{old.stem}.info.json").write_text(
        json.dumps({"upload_date": "20240517"}), encoding="utf-8"
    )

    report = upgrade.upgrade_share(settings, conn)
    assert report.moved == 1

    show_dir = settings.musicvideos_dir / "Artist One"
    season_dir = show_dir / "Season 01"
    new = season_dir / "Artist One - S01E01 - Song One.mp4"
    tvshow = ElementTree.fromstring((show_dir / "tvshow.nfo").read_text(encoding="utf-8"))
    assert tvshow.tag == "tvshow"
    assert tvshow.findtext("title") == "Artist One"
    show_ids = tvshow.findall("uniqueid")
    assert len(show_ids) == 1
    assert show_ids[0].get("type") == "vibarr"
    assert show_ids[0].get("default") == "true"
    assert show_ids[0].text == "vibarr-artist-1"

    document = ElementTree.fromstring(new.with_suffix(".nfo").read_text(encoding="utf-8"))
    assert document.tag == "episodedetails"
    assert document.findtext("title") == "Song One"
    assert document.findtext("showtitle") == "Artist One"
    assert document.findtext("season") == "1"
    assert document.findtext("episode") == "1"
    assert document.findtext("aired") == "2024-05-17"
    episode_id = document.find("uniqueid")
    assert episode_id is not None
    assert episode_id.get("type") == "vibarr"
    assert episode_id.text == "aaaaaaaaaa1"

    assert new.with_suffix(".jpg").read_bytes() == old_art_bytes
    assert (show_dir / "poster.jpg").read_bytes() == old_art_bytes
    assert (show_dir / "fanart.jpg").read_bytes() == old_art_bytes
    assert (season_dir / "Season01.jpg").read_bytes() == old_art_bytes
    assert not (season_dir / f"{new.stem}-fanart.jpg").exists()
    assert not (season_dir / f"{new.stem}-thumb.jpg").exists()
    conn.close()


def test_upgrade_share_never_renumbers_a_persisted_episode_number(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    _seed_share(conn, settings, video_id="aaaaaaaaaa1", song="Song One", episode_number=2)
    _seed_share(conn, settings, video_id="aaaaaaaaaa2", song="Song Two", episode_number=1)

    report = upgrade.upgrade_share(settings, conn)
    assert report.moved == 2
    season_dir = settings.musicvideos_dir / "Artist One" / "Season 01"
    assert (season_dir / "Artist One - S01E02 - Song One.mp4").is_file()
    assert (season_dir / "Artist One - S01E01 - Song Two.mp4").is_file()
    assert _episode_number(conn, "aaaaaaaaaa1") == 2
    assert _episode_number(conn, "aaaaaaaaaa2") == 1
    conn.close()


def test_upgrade_share_allocates_the_next_number_when_one_is_null(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    _seed_share(conn, settings, video_id="aaaaaaaaaa1", song="Song One", episode_number=1)
    _seed_share(conn, settings, video_id="aaaaaaaaaa2", song="Song Two", episode_number=None)

    report = upgrade.upgrade_share(settings, conn)
    assert report.moved == 2
    season_dir = settings.musicvideos_dir / "Artist One" / "Season 01"
    assert (season_dir / "Artist One - S01E01 - Song One.mp4").is_file()
    assert (season_dir / "Artist One - S01E02 - Song Two.mp4").is_file()
    assert _episode_number(conn, "aaaaaaaaaa1") == 1
    assert _episode_number(conn, "aaaaaaaaaa2") == 2
    conn.close()


def test_upgrade_share_is_idempotent_on_a_second_run(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    _seed_share(conn, settings, video_id="aaaaaaaaaa1", song="Song One", with_sidecars=True)
    _seed_share(conn, settings, video_id="aaaaaaaaaa2", song="Song Two", with_sidecars=True)

    first = upgrade.upgrade_share(settings, conn)
    assert first.moved == 2
    files = sorted(settings.musicvideos_dir.rglob("*"))
    mtimes = {path: path.stat().st_mtime_ns for path in files if path.is_file()}
    tvshow_path = settings.musicvideos_dir / "Artist One" / "tvshow.nfo"
    tvshow_bytes = tvshow_path.read_bytes()
    paths_before = {
        str(row["video_id"]): (str(row["path"]), row["episode_number"])
        for row in conn.execute("SELECT video_id, path, episode_number FROM video")
    }

    second = upgrade.upgrade_share(settings, conn)
    assert second.as_dict() == {
        "checked": 2,
        "moved": 0,
        "unchanged": 2,
        "missing": 0,
        "outside": 0,
        "conflicts": 0,
        "sidecars_removed": 0,
    }
    for path, mtime in mtimes.items():
        assert path.stat().st_mtime_ns == mtime
    assert tvshow_path.read_bytes() == tvshow_bytes
    paths_after = {
        str(row["video_id"]): (str(row["path"]), row["episode_number"])
        for row in conn.execute("SELECT video_id, path, episode_number FROM video")
    }
    assert paths_after == paths_before
    conn.close()


def test_upgrade_share_reports_a_collision_and_never_overwrites(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    old = _seed_share(conn, settings, with_sidecars=True, media=b"old-media")
    old_sidecar_bytes = {
        suffix: path.read_bytes() for suffix, path in _sidecars(old.parent, old.stem).items()
    }
    target = (
        settings.musicvideos_dir / "Artist One" / "Season 01" / "Artist One - S01E01 - Song One.mp4"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"sentinel-media")

    report = upgrade.upgrade_share(settings, conn)
    assert report.as_dict() == {
        "checked": 1,
        "moved": 0,
        "unchanged": 0,
        "missing": 0,
        "outside": 0,
        "conflicts": 1,
        "sidecars_removed": 0,
    }
    assert old.read_bytes() == b"old-media"
    for suffix, path in _sidecars(old.parent, old.stem).items():
        assert path.read_bytes() == old_sidecar_bytes[suffix]
    assert _db_path(conn, "aaaaaaaaaa1") == str(old)
    assert target.read_bytes() == b"sentinel-media"

    again = upgrade.upgrade_share(settings, conn)
    assert again.conflicts == 1
    assert again.moved == 0
    assert target.read_bytes() == b"sentinel-media"
    conn.close()


def test_upgrade_share_refuses_paths_outside_the_share(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    outside = settings.music_dir / "Artist One" / "Album One (2010)" / "Artist One - Song One.mp4"
    _seed_share(conn, settings, path=outside, with_sidecars=True)

    report = upgrade.upgrade_share(settings, conn)
    assert report.as_dict() == {
        "checked": 0,
        "moved": 0,
        "unchanged": 0,
        "missing": 0,
        "outside": 1,
        "conflicts": 0,
        "sidecars_removed": 0,
    }
    assert outside.is_file()
    for suffix, path in _sidecars(outside.parent, outside.stem).items():
        assert path.is_file(), suffix
    assert _db_path(conn, "aaaaaaaaaa1") == str(outside)
    conn.close()


def test_upgrade_share_counts_a_missing_video_without_touching_its_sidecars(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    missing = _seed_share(conn, settings, create_file=False)
    old_nfo = missing.parent / f"{missing.stem}.nfo"
    old_jpg = missing.parent / f"{missing.stem}.jpg"
    old_nfo.write_bytes(b"old-nfo")
    old_jpg.write_bytes(b"old-jpg")

    report = upgrade.upgrade_share(settings, conn)
    assert report.checked == 1
    assert report.missing == 1
    assert report.moved == 0
    assert old_nfo.read_bytes() == b"old-nfo"
    assert old_jpg.read_bytes() == b"old-jpg"
    assert _db_path(conn, "aaaaaaaaaa1") == str(missing)
    assert not missing.parent.joinpath("Season 01").exists()
    conn.close()


def test_upgrade_share_keeps_the_kodi_folder_art_and_leaves_other_artists_alone(
    tmp_path: Path,
) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    _seed_share(conn, settings, video_id="aaaaaaaaaa1", song="Song One", with_sidecars=True)
    _seed_share(
        conn,
        settings,
        video_id="aaaaaaaaaa2",
        artist_id=2,
        artist_name="Artist Two",
        song="Song Two",
        with_sidecars=True,
    )
    poster = settings.musicvideos_dir / "Artist One" / "poster.jpg"
    poster.write_bytes(b"kodi-poster")

    report = upgrade.upgrade_share(settings, conn)
    assert report.moved == 2
    assert report.sidecars_removed == 8
    assert poster.read_bytes() == b"kodi-poster"
    assert (settings.musicvideos_dir / "Artist One" / "fanart.jpg").is_file()
    two_show = settings.musicvideos_dir / "Artist Two"
    assert (two_show / "Season 01" / "Artist Two - S01E01 - Song Two.mp4").is_file()
    assert (two_show / "tvshow.nfo").is_file()
    assert _db_path(conn, "aaaaaaaaaa1") == str(
        settings.musicvideos_dir / "Artist One" / "Season 01" / "Artist One - S01E01 - Song One.mp4"
    )
    assert _db_path(conn, "aaaaaaaaaa2") == str(
        two_show / "Season 01" / "Artist Two - S01E01 - Song Two.mp4"
    )
    conn.close()


def test_upgrade_share_does_not_repoint_symlink_mode_album_links(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    old = _seed_share(conn, settings)
    album = settings.music_dir / "Artist One" / "Album One (2010)"
    link = album / "Artist One - Album One - 01 - Song One - Song One-video.mp4"
    link.symlink_to(old)
    before = sorted(str(path) for path in settings.music_dir.rglob("*"))
    readlink_before = os.readlink(link)

    report = upgrade.upgrade_share(settings, conn)
    assert report.moved == 1
    assert link.is_symlink()
    assert os.readlink(link) == readlink_before == str(old)
    assert sorted(str(path) for path in settings.music_dir.rglob("*")) == before
    conn.close()


def test_cli_upgrade_share_prints_one_json_summary_and_creates_no_job_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    _seed_share(conn, settings, with_sidecars=True)
    conn.close()

    for name, value in (
        ("VIBARR_DB_PATH", str(settings.db_path)),
        ("VIBARR_MUSIC_DIR", str(settings.music_dir)),
        ("VIBARR_MUSICVIDEOS_DIR", str(settings.musicvideos_dir)),
        ("VIBARR_API_KEY", "test-api-key"),
        ("VIBARR_NFO_PROFILE", "plex-series"),
    ):
        monkeypatch.setenv(name, value)

    assert cli.main(["upgrade-share"]) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    summary = json.loads(lines[-1])
    assert summary == {
        "checked": 1,
        "moved": 1,
        "unchanged": 0,
        "missing": 0,
        "outside": 0,
        "conflicts": 0,
        "sidecars_removed": 4,
    }
    check = connect(settings)
    job_count = check.execute("SELECT COUNT(*) FROM job").fetchone()
    assert job_count is not None and int(job_count[0]) == 0
    check.close()

    assert cli.main(["upgrade-share"]) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    second = json.loads(lines[-1])
    assert second["moved"] == 0
    assert second["unchanged"] == 1
    check = connect(settings)
    job_count = check.execute("SELECT COUNT(*) FROM job").fetchone()
    assert job_count is not None and int(job_count[0]) == 0
    check.close()
