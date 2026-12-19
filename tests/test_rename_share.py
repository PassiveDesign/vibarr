"""rename-share: rename off the Plex type token, sidecars, DB path, containment, idempotency."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from m3_fixtures import NOW, connect, m3_settings, mp4_bytes, seed_library

from vibarr import cli, naming, rename
from vibarr.config import Settings

SIDECAR_SUFFIXES = (".nfo", ".jpg", "-fanart.jpg", "-thumb.jpg", ".description", ".info.json")


def _sidecars(folder: Path, stem: str) -> dict[str, Path]:
    return {suffix: folder / f"{stem}{suffix}" for suffix in SIDECAR_SUFFIXES}


def _seed_share(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    video_id: str = "aaaaaaaaaa1",
    artist_name: str = "Artist One",
    song: str = "Song One",
    content_type: str = "music_video",
    file_name: str | None = None,
    path: Path | None = None,
    media: bytes | None = None,
    create_file: bool = True,
    with_sidecars: bool = False,
    status: str = "downloaded",
) -> Path:
    """Seed one obtained video row and write its share file (and optional old-stem sidecars)."""
    seed_library(
        conn,
        settings,
        artist_name=artist_name,
        video_id=video_id,
        song_title=song,
        track_filename=f"Artist One - Album One - 01 - {song}.flac",
        content_type=content_type,
        status=status,
        decision="auto",
    )
    if path is None:
        folder = settings.musicvideos_dir / artist_name
        folder.mkdir(parents=True, exist_ok=True)
        name = file_name or naming.global_filename(
            artist_name,
            song,
            content_type,  # type: ignore[arg-type]
        )
        target = folder / name
    else:
        target = path
    if create_file:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(media if media is not None else mp4_bytes())
        if with_sidecars:
            for suffix, sidecar in _sidecars(target.parent, target.stem).items():
                sidecar.write_bytes(f"sidecar{suffix}".encode())
    conn.execute(
        "UPDATE video SET path = ?, status = ?, published_at = ?, downloaded_at = ?, quality = ? "
        "WHERE video_id = ?",
        (str(target), status, NOW, NOW, "1080p", video_id),
    )
    conn.commit()
    return target


def _db_path(conn: sqlite3.Connection, video_id: str) -> str:
    row = conn.execute("SELECT path FROM video WHERE video_id = ?", (video_id,)).fetchone()
    assert row is not None
    return str(row["path"])


def test_rename_share_renames_file_sidecars_and_db_path(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    old = _seed_share(
        conn, settings, file_name="Artist One - Song One-video.mp4", with_sidecars=True
    )
    old_sidecar_bytes = {
        suffix: path.read_bytes() for suffix, path in _sidecars(old.parent, old.stem).items()
    }

    report = rename.rename_share(settings, conn)
    assert report.as_dict() == {
        "checked": 1,
        "renamed": 1,
        "unchanged": 0,
        "missing": 0,
        "outside": 0,
        "conflicts": 0,
    }

    new = old.parent / "Artist One - Song One.mp4"
    assert new.is_file()
    assert new.read_bytes() == mp4_bytes()
    assert not old.exists()
    for suffix in SIDECAR_SUFFIXES:
        old_sidecar = old.parent / f"{old.stem}{suffix}"
        new_sidecar = new.parent / f"{new.stem}{suffix}"
        assert new_sidecar.is_file()
        assert new_sidecar.read_bytes() == old_sidecar_bytes[suffix]
        assert not old_sidecar.exists()
    assert _db_path(conn, "aaaaaaaaaa1") == str(new)
    job_count = conn.execute("SELECT COUNT(*) FROM job").fetchone()
    assert job_count is not None and int(job_count[0]) == 0
    conn.close()


def test_rename_share_summary_reports_every_count_with_exact_keys(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    # renamed: an old -video share file
    _seed_share(
        conn,
        settings,
        video_id="aaaaaaaaaa1",
        song="Song One",
        file_name="Artist One - Song One-video.mp4",
    )
    # unchanged: already plain share file
    _seed_share(
        conn,
        settings,
        video_id="aaaaaaaaaa2",
        song="Song Two",
        file_name="Artist One - Song Two.mp4",
    )
    # missing: row present, file absent
    _seed_share(conn, settings, video_id="aaaaaaaaaa3", song="Song Three", create_file=False)
    # outside: row path under the music library, not the share
    outside_path = settings.music_dir / "Album One (2010)" / "Artist One - Song Four-video.mp4"
    _seed_share(conn, settings, video_id="aaaaaaaaaa4", song="Song Four", path=outside_path)
    # conflict: old -video file whose plain target already exists
    _seed_share(
        conn,
        settings,
        video_id="aaaaaaaaaa5",
        song="Song Five",
        file_name="Artist One - Song Five-video.mp4",
    )
    (settings.musicvideos_dir / "Artist One" / "Artist One - Song Five.mp4").write_bytes(
        b"existing-target"
    )

    report = rename.rename_share(settings, conn)
    assert list(report.as_dict()) == [
        "checked",
        "renamed",
        "unchanged",
        "missing",
        "outside",
        "conflicts",
    ]
    assert report.as_dict() == {
        "checked": 4,
        "renamed": 1,
        "unchanged": 1,
        "missing": 1,
        "outside": 1,
        "conflicts": 1,
    }
    assert report.checked == report.renamed + report.unchanged + report.missing + report.conflicts
    conn.close()


def test_rename_share_reports_a_conflict_and_leaves_both_files_alone(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    folder = settings.musicvideos_dir / "Artist One"
    old = _seed_share(
        conn,
        settings,
        file_name="Artist One - Song One-video.mp4",
        media=b"old-media",
    )
    old_nfo = folder / "Artist One - Song One-video.nfo"
    old_nfo.write_bytes(b"old-nfo")
    target = folder / "Artist One - Song One.mp4"
    target.write_bytes(b"target-media")

    report = rename.rename_share(settings, conn)
    assert (report.checked, report.conflicts, report.renamed, report.unchanged) == (1, 1, 0, 0)
    assert old.read_bytes() == b"old-media"
    assert target.read_bytes() == b"target-media"
    assert old_nfo.read_bytes() == b"old-nfo"
    assert not (folder / "Artist One - Song One.nfo").exists()
    assert _db_path(conn, "aaaaaaaaaa1") == str(old)

    again = rename.rename_share(settings, conn)
    assert again.as_dict() == report.as_dict()
    conn.close()


def test_rename_share_conflict_when_a_sidecar_target_exists(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    folder = settings.musicvideos_dir / "Artist One"
    old = _seed_share(conn, settings, file_name="Artist One - Song One-video.mp4")
    old_nfo = folder / "Artist One - Song One-video.nfo"
    old_nfo.write_bytes(b"old-nfo")
    new_nfo = folder / "Artist One - Song One.nfo"
    new_nfo.write_bytes(b"new-nfo")
    media_before = old.read_bytes()

    report = rename.rename_share(settings, conn)
    assert report.conflicts == 1
    assert report.renamed == 0
    assert old.is_file()
    assert old.read_bytes() == media_before
    assert old_nfo.read_bytes() == b"old-nfo"
    assert new_nfo.read_bytes() == b"new-nfo"
    assert not (folder / "Artist One - Song One.mp4").exists()
    assert _db_path(conn, "aaaaaaaaaa1") == str(old)
    conn.close()


def test_rename_share_refuses_paths_outside_the_musicvideos_share(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    outside = (
        settings.music_dir / "Artist One" / "Album One (2010)" / "Artist One - Song One-video.mp4"
    )
    _seed_share(conn, settings, path=outside)

    report = rename.rename_share(settings, conn)
    assert report.as_dict() == {
        "checked": 0,
        "renamed": 0,
        "unchanged": 0,
        "missing": 0,
        "outside": 1,
        "conflicts": 0,
    }
    assert outside.is_file()
    assert not (outside.parent / "Artist One - Song One.mp4").exists()
    assert _db_path(conn, "aaaaaaaaaa1") == str(outside)
    conn.close()


def test_rename_share_leaves_sidecars_when_the_video_is_missing(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    missing = _seed_share(
        conn,
        settings,
        file_name="Artist One - Song One-video.mp4",
        create_file=False,
    )
    old_nfo = missing.parent / f"{missing.stem}.nfo"
    old_jpg = missing.parent / f"{missing.stem}.jpg"
    old_nfo.write_bytes(b"old-nfo")
    old_jpg.write_bytes(b"old-jpg")

    report = rename.rename_share(settings, conn)
    assert (report.checked, report.missing, report.renamed) == (1, 1, 0)
    assert old_nfo.read_bytes() == b"old-nfo"
    assert old_jpg.read_bytes() == b"old-jpg"
    assert not (missing.parent / "Artist One - Song One.mp4").exists()
    assert not (missing.parent / "Artist One - Song One.nfo").exists()
    assert _db_path(conn, "aaaaaaaaaa1") == str(missing)
    conn.close()


def test_rename_share_is_idempotent_on_a_second_run(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    old = _seed_share(conn, settings, file_name="Artist One - Song One-video.mp4")

    first = rename.rename_share(settings, conn)
    assert first.renamed == 1
    new = old.parent / "Artist One - Song One.mp4"
    mtime = new.stat().st_mtime_ns
    path_after_first = _db_path(conn, "aaaaaaaaaa1")

    second = rename.rename_share(settings, conn)
    assert second.as_dict() == {
        "checked": 1,
        "renamed": 0,
        "unchanged": 1,
        "missing": 0,
        "outside": 0,
        "conflicts": 0,
    }
    assert new.stat().st_mtime_ns == mtime
    assert _db_path(conn, "aaaaaaaaaa1") == path_after_first == str(new)
    conn.close()


def test_rename_share_strips_every_music_video_type_token(tmp_path: Path) -> None:
    for content_type, token in naming.CONTENT_TOKENS.items():
        settings = m3_settings(tmp_path / content_type)
        conn = connect(settings)
        old = _seed_share(
            conn,
            settings,
            content_type=content_type,
            file_name=f"Artist One - Song One{token}.mp4",
        )
        report = rename.rename_share(settings, conn)
        new = old.parent / "Artist One - Song One.mp4"
        assert report.renamed == 1
        assert report.as_dict()["renamed"] == 1
        assert new.is_file()
        assert not old.exists()
        assert _db_path(conn, "aaaaaaaaaa1") == str(new)
        conn.close()


def test_rename_share_keeps_a_name_that_already_equals_the_canonical_share_name(
    tmp_path: Path,
) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    canonical = naming.global_filename("Artist One", "Song One -video", "music_video")
    assert canonical == "Artist One - Song One -video.mp4"
    old = _seed_share(conn, settings, song="Song One -video", file_name=canonical)

    report = rename.rename_share(settings, conn)
    assert (report.unchanged, report.renamed) == (1, 0)
    assert old.is_file()
    assert _db_path(conn, "aaaaaaaaaa1") == str(old)
    conn.close()


def test_rename_share_leaves_unrelated_files_in_the_artist_folder(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    old = _seed_share(conn, settings, file_name="Artist One - Song One-video.mp4")
    folder = old.parent
    poster = folder / "poster.jpg"
    poster.write_bytes(b"poster-bytes")
    other_video = folder / "Artist Two - Song.mp4"
    other_nfo = folder / "Artist Two - Song.nfo"
    other_video.write_bytes(b"other-video")
    other_nfo.write_bytes(b"other-nfo")

    report = rename.rename_share(settings, conn)
    assert report.renamed == 1
    assert poster.read_bytes() == b"poster-bytes"
    assert other_video.read_bytes() == b"other-video"
    assert other_nfo.read_bytes() == b"other-nfo"
    assert other_nfo.is_file()
    assert (folder / "Artist One - Song One.mp4").is_file()
    conn.close()


def test_cli_rename_share_prints_one_json_summary_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    old = _seed_share(conn, settings, file_name="Artist One - Song One-video.mp4")
    conn.close()

    for name, value in (
        ("VIBARR_DB_PATH", str(settings.db_path)),
        ("VIBARR_MUSIC_DIR", str(settings.music_dir)),
        ("VIBARR_MUSICVIDEOS_DIR", str(settings.musicvideos_dir)),
        ("VIBARR_API_KEY", "test-api-key"),
    ):
        monkeypatch.setenv(name, value)

    exit_code = cli.main(["rename-share"])
    assert exit_code == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    summary = json.loads(lines[-1])
    assert summary == {
        "checked": 1,
        "renamed": 1,
        "unchanged": 0,
        "missing": 0,
        "outside": 0,
        "conflicts": 0,
    }
    new = old.parent / "Artist One - Song One.mp4"
    assert new.is_file()
    assert not old.exists()
    check = connect(settings)
    assert _db_path(check, "aaaaaaaaaa1") == str(new)
    job_count = check.execute("SELECT COUNT(*) FROM job").fetchone()
    assert job_count is not None and int(job_count[0]) == 0
    check.close()


def test_cli_rename_share_second_run_reports_zero_renamed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    _seed_share(conn, settings, file_name="Artist One - Song One-video.mp4")
    conn.close()

    for name, value in (
        ("VIBARR_DB_PATH", str(settings.db_path)),
        ("VIBARR_MUSIC_DIR", str(settings.music_dir)),
        ("VIBARR_MUSICVIDEOS_DIR", str(settings.musicvideos_dir)),
        ("VIBARR_API_KEY", "test-api-key"),
    ):
        monkeypatch.setenv(name, value)

    assert cli.main(["rename-share"]) == 0
    capsys.readouterr()
    assert cli.main(["rename-share"]) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    summary = json.loads(lines[-1])
    assert summary["renamed"] == 0
    assert summary["unchanged"] == 1
