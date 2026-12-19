"""Backfill CLI (``nfo-refresh``): idempotency, containment, missing count, media untouched."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from xml.etree import ElementTree

import pytest
from m3_fixtures import NOW, connect, m3_settings, mp4_bytes, seed_library

from vibarr import cli, nfo, rename
from vibarr.config import Settings

THUMB_BYTES = b"\xff\xd8\xff\xe0fixture-thumb"


def _seed_placed(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    video_id: str = "aaaaaaaaaa1",
    song: str = "Song One",
    index: int = 1,
    with_thumb: bool = True,
    info: dict[str, object] | None = None,
    published_at: str | None = None,
    create_file: bool = True,
    path: Path | None = None,
) -> Path:
    """Seed one obtained video with a real file in the artist folder of the share."""
    seed_library(
        conn,
        settings,
        video_id=video_id,
        song_title=song,
        track_filename=f"Artist One - Album One - {index:02d} - {song}.flac",
        status="downloaded",
        decision="auto",
    )
    if path is None:
        folder = settings.musicvideos_dir / "Artist One"
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"Artist One - {song}.mp4"
    else:
        target = path
    if create_file:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(mp4_bytes())
        stem = target.with_suffix("")
        if with_thumb:
            (stem.parent / f"{stem.name}-thumb.jpg").write_bytes(THUMB_BYTES)
        if info is not None:
            (stem.parent / f"{stem.name}.info.json").write_text(json.dumps(info), encoding="utf-8")
    conn.execute(
        "UPDATE video SET path = ?, status = 'downloaded', published_at = ?, "
        "downloaded_at = ?, quality = ? WHERE video_id = ?",
        (str(target), published_at, NOW, "1080p", video_id),
    )
    conn.commit()
    return target


def test_backfill_writes_a_movie_nfo_and_plex_art_per_shared_file(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex")
    conn = connect(settings)
    first = _seed_placed(conn, settings, video_id="aaaaaaaaaa1", song="Song One", index=1)
    second = _seed_placed(conn, settings, video_id="aaaaaaaaaa2", song="Song Two", index=2)

    report = nfo.backfill(settings, conn)
    assert report.checked == 2
    assert report.written == 2
    assert report.unchanged == 0
    assert report.missing == 0
    assert report.skipped_outside == 0

    for target in (first, second):
        document = ElementTree.fromstring(target.with_suffix(".nfo").read_text(encoding="utf-8"))
        assert document.tag == "movie"
        assert target.with_suffix(".jpg").is_file()
        assert target.with_name(f"{target.stem}-fanart.jpg").is_file()
        assert target.with_suffix(".jpg").read_bytes() == THUMB_BYTES
        assert target.with_name(f"{target.stem}-fanart.jpg").read_bytes() == THUMB_BYTES

    # Two videos in one artist folder never share a sidecar.
    assert first.with_suffix(".nfo") != second.with_suffix(".nfo")
    assert first.with_suffix(".jpg") != second.with_suffix(".jpg")
    assert (
        ElementTree.fromstring(first.with_suffix(".nfo").read_text(encoding="utf-8")).findtext(
            "title"
        )
        == "Song One"
    )
    assert (
        ElementTree.fromstring(second.with_suffix(".nfo").read_text(encoding="utf-8")).findtext(
            "title"
        )
        == "Song Two"
    )
    conn.close()


def test_backfill_is_idempotent(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex")
    conn = connect(settings)
    target = _seed_placed(conn, settings)

    first = nfo.backfill(settings, conn)
    assert first.written > 0
    nfo_bytes = target.with_suffix(".nfo").read_bytes()
    nfo_mtime = target.with_suffix(".nfo").stat().st_mtime_ns

    second = nfo.backfill(settings, conn)
    assert second.written == 0
    assert second.unchanged == second.checked
    assert target.with_suffix(".nfo").read_bytes() == nfo_bytes
    assert target.with_suffix(".nfo").stat().st_mtime_ns == nfo_mtime
    conn.close()


def test_backfill_uses_premiered_from_the_sibling_info_json(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex")
    conn = connect(settings)
    target = _seed_placed(
        conn,
        settings,
        video_id="aaaaaaaaaa1",
        song="Song One",
        index=1,
        info={"upload_date": "20240517"},
        published_at="2023-01-02T00:00:00Z",
    )
    target_only_db = _seed_placed(
        conn,
        settings,
        video_id="aaaaaaaaaa2",
        song="Song Two",
        index=2,
        with_thumb=False,
        published_at="2023-01-02T05:00:00Z",
    )
    target_none = _seed_placed(
        conn,
        settings,
        video_id="aaaaaaaaaa3",
        song="Song Three",
        index=3,
        with_thumb=False,
        published_at=None,
    )

    nfo.backfill(settings, conn)

    info_doc = ElementTree.fromstring(target.with_suffix(".nfo").read_text(encoding="utf-8"))
    assert info_doc.findtext("premiered") == "2024-05-17"
    db_doc = ElementTree.fromstring(target_only_db.with_suffix(".nfo").read_text(encoding="utf-8"))
    assert db_doc.findtext("premiered") == "2023-01-02"
    none_doc = ElementTree.fromstring(target_none.with_suffix(".nfo").read_text(encoding="utf-8"))
    assert none_doc.find("premiered") is None
    assert none_doc.findtext("year") == "2010"
    conn.close()


def test_backfill_skips_missing_files_with_a_count(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex")
    conn = connect(settings)
    present = _seed_placed(conn, settings, video_id="aaaaaaaaaa1", song="Song One", index=1)
    missing = _seed_placed(
        conn,
        settings,
        video_id="aaaaaaaaaa2",
        song="Song Two",
        index=2,
        create_file=False,
    )

    report = nfo.backfill(settings, conn)
    assert report.checked == 2
    assert report.missing == 1
    assert report.written == 1
    assert present.with_suffix(".nfo").is_file()
    assert not missing.with_suffix(".nfo").exists()
    conn.close()


def test_backfill_refuses_paths_outside_the_musicvideos_share(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex")
    conn = connect(settings)
    outside = settings.music_dir / "Artist One" / "Album One (2010)" / "outside-video.mp4"
    _seed_placed(conn, settings, path=outside)

    report = nfo.backfill(settings, conn)
    assert report.skipped_outside == 1
    assert report.checked == 0
    assert report.written == 0
    assert not outside.with_suffix(".nfo").exists()
    assert not outside.with_suffix(".jpg").exists()
    conn.close()


def test_backfill_never_touches_media_or_track_files(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex")
    conn = connect(settings)
    target = _seed_placed(conn, settings)
    track = (
        settings.music_dir
        / "Artist One"
        / "Album One (2010)"
        / ("Artist One - Album One - 01 - Song One.flac")
    )
    media_before = (target.read_bytes(), target.stat().st_mtime_ns)
    track_before = (track.read_bytes(), track.stat().st_mtime_ns)

    nfo.backfill(settings, conn)

    assert (target.read_bytes(), target.stat().st_mtime_ns) == media_before
    assert (track.read_bytes(), track.stat().st_mtime_ns) == track_before
    conn.close()


def test_backfill_in_the_kodi_profile_rewrites_the_kodi_nfo(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="kodi")
    conn = connect(settings)
    target = _seed_placed(conn, settings)

    report = nfo.backfill(settings, conn)
    assert report.written == 1
    document = ElementTree.fromstring(target.with_suffix(".nfo").read_text(encoding="utf-8"))
    assert document.tag == "musicvideo"
    assert not target.with_suffix(".jpg").exists()
    assert not target.with_name(f"{target.stem}-fanart.jpg").exists()
    conn.close()


def test_backfill_ignores_the_write_nfo_setting(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex", VIBARR_WRITE_NFO="false")
    conn = connect(settings)
    target = _seed_placed(conn, settings)

    report = nfo.backfill(settings, conn)
    assert report.written == 1
    assert target.with_suffix(".nfo").is_file()
    assert target.with_suffix(".jpg").is_file()
    conn.close()


def test_cli_nfo_refresh_prints_one_json_summary_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex")
    conn = connect(settings)
    _seed_placed(conn, settings)
    conn.close()

    for name, value in (
        ("VIBARR_DB_PATH", str(settings.db_path)),
        ("VIBARR_MUSIC_DIR", str(settings.music_dir)),
        ("VIBARR_MUSICVIDEOS_DIR", str(settings.musicvideos_dir)),
        ("VIBARR_API_KEY", "test-api-key"),
        ("VIBARR_NFO_PROFILE", "plex"),
    ):
        monkeypatch.setenv(name, value)

    exit_code = cli.main(["nfo-refresh"])
    assert exit_code == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    summary = json.loads(lines[-1])
    assert set(summary) == {"checked", "written", "unchanged", "missing", "skipped_outside"}
    assert summary["checked"] == 1
    assert summary["written"] == 1

    check = connect(settings)
    job_count = check.execute("SELECT COUNT(*) FROM job").fetchone()
    assert job_count is not None and int(job_count[0]) == 0
    check.close()


def test_backfill_after_rename_share_writes_the_new_stem_sidecars(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex")
    conn = connect(settings)
    old = settings.musicvideos_dir / "Artist One" / "Artist One - Song One-video.mp4"
    seeded = _seed_placed(conn, settings, path=old, with_thumb=True)
    assert seeded == old

    first = nfo.backfill(settings, conn)
    assert first.written > 0
    assert old.with_suffix(".nfo").is_file()
    assert old.with_suffix(".jpg").is_file()
    assert old.with_name(f"{old.stem}-fanart.jpg").is_file()

    report = rename.rename_share(settings, conn)
    assert report.renamed == 1
    new = old.with_name("Artist One - Song One.mp4")
    assert new.is_file()
    assert new.with_suffix(".nfo").is_file()
    assert new.with_suffix(".jpg").is_file()
    assert new.with_name(f"{new.stem}-fanart.jpg").is_file()
    assert new.with_name(f"{new.stem}-thumb.jpg").is_file()
    for suffix in (".nfo", ".jpg", "-fanart.jpg", "-thumb.jpg"):
        assert not (old.parent / f"{old.stem}{suffix}").exists()

    second = nfo.backfill(settings, conn)
    assert second.checked == 1
    assert second.written == 0
    assert second.unchanged == 1
    assert second.missing == 0
    assert second.skipped_outside == 0
    assert ElementTree.fromstring(new.with_suffix(".nfo").read_text(encoding="utf-8")).tag == (
        "movie"
    )

    third = nfo.backfill(settings, conn)
    assert third.written == 0
    conn.close()


def _seed_series_placed(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    video_id: str = "aaaaaaaaaa1",
    song: str = "Song One",
    episode_number: int | None = 1,
    with_art: bool = True,
) -> Path:
    """Seed a placed row at ``Artist One/Season 01/<episode>`` with a ``<stem>.jpg`` thumb."""
    seed_library(
        conn,
        settings,
        video_id=video_id,
        song_title=song,
        track_filename=f"Artist One - Album One - 01 - {song}.flac",
        status="downloaded",
        decision="auto",
    )
    shown = episode_number if episode_number is not None else 1
    target = (
        settings.musicvideos_dir
        / "Artist One"
        / "Season 01"
        / f"Artist One - S01E{shown:02d} - {song}.mp4"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(mp4_bytes())
    if with_art:
        target.with_suffix(".jpg").write_bytes(THUMB_BYTES)
    conn.execute(
        "UPDATE video SET path = ?, status = 'downloaded', published_at = ?, "
        "downloaded_at = ?, quality = ?, episode_number = ? WHERE video_id = ?",
        (str(target), "2020-01-01T00:00:00Z", NOW, "1080p", episode_number, video_id),
    )
    conn.commit()
    return target


def test_backfill_in_the_series_profile_writes_episode_and_show_sidecars_idempotently(
    tmp_path: Path,
) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    first = _seed_series_placed(
        conn, settings, video_id="aaaaaaaaaa1", song="Song One", episode_number=1
    )
    second = _seed_series_placed(
        conn, settings, video_id="aaaaaaaaaa2", song="Song Two", episode_number=2
    )

    report = nfo.backfill(settings, conn)
    assert report.checked == 2
    assert report.written == 2
    assert report.unchanged == 0
    assert report.missing == 0
    assert report.skipped_outside == 0

    for target, number in ((first, "1"), (second, "2")):
        document = ElementTree.fromstring(target.with_suffix(".nfo").read_text(encoding="utf-8"))
        assert document.tag == "episodedetails"
        assert document.findtext("episode") == number
    show_dir = settings.musicvideos_dir / "Artist One"
    assert (show_dir / "tvshow.nfo").is_file()
    assert (show_dir / "poster.jpg").is_file()
    assert (show_dir / "fanart.jpg").is_file()
    assert (show_dir / "Season 01" / "Season01.jpg").is_file()

    watched = [
        first,
        first.with_suffix(".nfo"),
        first.with_suffix(".jpg"),
        second.with_suffix(".nfo"),
        second.with_suffix(".jpg"),
        show_dir / "tvshow.nfo",
        show_dir / "poster.jpg",
        show_dir / "fanart.jpg",
        show_dir / "Season 01" / "Season01.jpg",
    ]
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in watched}
    again = nfo.backfill(settings, conn)
    assert again.checked == 2
    assert again.written == 0
    assert again.unchanged == 2
    for path, expected in before.items():
        assert (path.read_bytes(), path.stat().st_mtime_ns) == expected
    conn.close()


def test_backfill_in_the_series_profile_assigns_a_missing_episode_number(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    target = _seed_series_placed(
        conn, settings, video_id="aaaaaaaaaa1", song="Song One", episode_number=None
    )
    outside = settings.music_dir / "Artist One" / "Album One (2010)" / "outside-video.mp4"
    _seed_placed(conn, settings, video_id="aaaaaaaaaa2", song="Song Two", index=2, path=outside)

    report = nfo.backfill(settings, conn)
    assert report.checked == 1
    assert report.skipped_outside == 1
    assert report.missing == 0
    row = conn.execute("SELECT episode_number FROM video WHERE video_id = 'aaaaaaaaaa1'").fetchone()
    assert row is not None and int(row["episode_number"]) == 1
    document = ElementTree.fromstring(target.with_suffix(".nfo").read_text(encoding="utf-8"))
    assert document.tag == "episodedetails"
    assert document.findtext("episode") == "1"
    assert not outside.with_suffix(".nfo").exists()
    conn.close()


def test_backfill_in_the_series_profile_refuses_a_flat_layout_and_the_cli_reports_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    flat = _seed_placed(conn, settings)
    with pytest.raises(RuntimeError) as excinfo:
        nfo.backfill(settings, conn)
    assert "upgrade-share" in str(excinfo.value)
    assert not flat.with_suffix(".nfo").exists()
    assert not (flat.parent / "tvshow.nfo").exists()
    conn.close()

    for name, value in (
        ("VIBARR_DB_PATH", str(settings.db_path)),
        ("VIBARR_MUSIC_DIR", str(settings.music_dir)),
        ("VIBARR_MUSICVIDEOS_DIR", str(settings.musicvideos_dir)),
        ("VIBARR_API_KEY", "test-api-key"),
        ("VIBARR_NFO_PROFILE", "plex-series"),
    ):
        monkeypatch.setenv(name, value)

    exit_code = cli.main(["nfo-refresh"])
    assert exit_code == 1
    captured = capsys.readouterr()
    assert '"checked"' not in captured.out
    error_lines = [line for line in captured.err.splitlines() if line.strip()]
    assert json.loads(error_lines[-1]) == {"error": "RuntimeError"}
    check = connect(settings)
    job_count = check.execute("SELECT COUNT(*) FROM job").fetchone()
    assert job_count is not None and int(job_count[0]) == 0
    check.close()
