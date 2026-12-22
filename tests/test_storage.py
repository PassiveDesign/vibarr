"""Storage tests: atomic placement, the owned-directory deletion rule, relink moves, cleanup."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from vibarr import db, download, storage
from vibarr.config import Settings, load_settings

NOW = "2026-12-10T00:00:00Z"


def make_settings(tmp_path: Path) -> Settings:
    return load_settings(
        {
            "VIBARR_DB_PATH": str(tmp_path / "config" / "vibarr.db"),
            "VIBARR_MUSIC_DIR": str(tmp_path / "music"),
            "VIBARR_MUSICVIDEOS_DIR": str(tmp_path / "musicvideos"),
            "VIBARR_API_KEY": "test-api-key",
        }
    )


def connect(settings: Settings) -> sqlite3.Connection:
    db.migrate(settings.db_path)
    return db.connect(settings.db_path)


def test_atomic_copy_leaves_no_part_file_and_reports_replacement(tmp_path: Path) -> None:
    source = tmp_path / "staged.mp4"
    source.write_bytes(b"payload")
    target = tmp_path / "out" / "video.mp4"

    assert storage.atomic_copy(source, target) is False
    assert target.read_bytes() == b"payload"
    assert not list(target.parent.glob("*.part"))

    source.write_bytes(b"new payload")
    assert storage.atomic_copy(source, target) is True
    assert target.read_bytes() == b"new payload"


def test_atomic_write_is_atomic_and_creates_parents(tmp_path: Path) -> None:
    target = storage.atomic_write(tmp_path / "a" / "b" / "file.nfo", "<musicvideo/>")
    assert target.read_text(encoding="utf-8") == "<musicvideo/>"
    assert not list(target.parent.glob("*.part"))


def test_atomic_write_failure_removes_the_unique_part_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "a.nfo"
    storage.atomic_write(target, b"old")
    seen: list[Path] = []

    def boom(src: object, dst: object) -> None:
        seen.append(Path(str(src)))
        raise OSError("replace failed")

    monkeypatch.setattr(storage.os, "replace", boom)
    with pytest.raises(OSError):
        storage.atomic_write(target, b"new")

    assert target.read_bytes() == b"old"
    assert list(target.parent.glob("*.part")) == []
    assert len(seen) == 1
    assert seen[0].parent == target.parent
    assert seen[0].name.endswith(".part")
    assert seen[0].name != "a.nfo.part"


def test_concurrent_atomic_write_to_one_target_never_raises_or_leaves_parts(
    tmp_path: Path,
) -> None:
    target = tmp_path / "share" / "tvshow.nfo"
    valid = [f"<tvshow><title>writer {i}</title></tvshow>".encode() for i in range(8)]
    storage.atomic_write(target, valid[0])
    barrier = threading.Barrier(8)
    errors: list[BaseException] = []
    violations: list[bytes] = []
    done = threading.Event()

    def writer(index: int) -> None:
        try:
            barrier.wait()
            for _ in range(20):
                storage.atomic_write(target, valid[index])
        except BaseException as exc:  # noqa: BLE001 - the test records every failure
            errors.append(exc)

    def reader() -> None:
        while not done.is_set():
            snapshot = target.read_bytes()
            if snapshot not in valid:
                violations.append(snapshot)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
    reader_thread = threading.Thread(target=reader)
    reader_thread.start()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    done.set()
    reader_thread.join(timeout=10)

    assert errors == []
    assert violations == []
    assert target.read_bytes() in valid
    assert list(target.parent.glob("*.part")) == []


def test_remove_owned_file_deletes_inside_musicvideos_and_records_the_event(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    conn = connect(settings)
    owned = settings.musicvideos_dir / "Artist One" / "video.mp4"
    owned.parent.mkdir(parents=True)
    owned.write_bytes(b"x")

    result = storage.remove_owned_file(
        settings, conn, owned, reason="test", artist_id=1, video_id="aaaaaaaaaa1"
    )
    assert result.deleted is True
    assert not owned.exists()
    rows = conn.execute("SELECT kind, payload_json FROM event").fetchall()
    assert any(row["kind"] == "file_removed" for row in rows)
    conn.close()


def test_remove_owned_file_refuses_inside_the_music_share(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = connect(settings)
    album = settings.music_dir / "Artist One" / "Album One (2010)"
    album.mkdir(parents=True)
    audio = album / "Artist One - Album One - 01 - Song One.flac"
    audio.write_bytes(b"audio")
    video = album / "Artist One - Album One - 01 - Song One - Song One-video.mp4"
    video.write_bytes(b"video")

    result = storage.remove_owned_file(settings, conn, video, reason="test")
    assert result.deleted is False
    assert result.reason.startswith("refused")
    assert video.exists()
    assert audio.exists()
    row = conn.execute("SELECT payload_json FROM event WHERE kind = 'file_removed'").fetchone()
    assert row is not None
    assert '"refused": true' in str(row["payload_json"])
    conn.close()


def test_move_placed_file_moves_and_logs_both_sides(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = connect(settings)
    source = settings.musicvideos_dir / "Artist One" / "global.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"video")
    target = settings.music_dir / "Artist One" / "Album (2010)" / "inline-video.mp4"

    storage.move_placed_file(settings, conn, source, target, artist_id=1, video_id="aaaaaaaaaa1")
    assert target.is_file()
    assert not source.exists()
    payload = conn.execute("SELECT payload_json FROM event WHERE kind = 'file_removed'").fetchone()
    assert payload is not None
    assert "moved_to" in str(payload["payload_json"])
    conn.close()


def test_cleanup_removes_orphan_parts_but_keeps_staging_and_fresh_files(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = connect(settings)
    album = settings.music_dir / "Artist One" / "Album One (2010)"
    album.mkdir(parents=True)
    orphan = album / ".vibarr-abcd1234.part"
    orphan.write_bytes(b"partial")
    old = time.time() - storage.PART_MIN_AGE_S - 60
    os.utime(orphan, (old, old))
    staged = settings.staging_dir / "aaaaaaaaaa1" / "aaaaaaaaaa1.mp4.part"
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"partial")
    stale = settings.staging_dir / "aaaaaaaaaa9"
    stale.mkdir(parents=True)
    old = time.time() - storage.STAGING_MAX_AGE_S - 60
    os.utime(stale, (old, old))

    removals = storage.cleanup_partial_files(settings, conn)
    paths = {removal.path for removal in removals}
    assert orphan in paths
    assert stale in paths
    assert staged.exists(), "in-flight staging files must survive: they are the resume point"
    assert not orphan.exists()
    conn.close()


def test_record_placement_writes_the_full_naming_input_payload(
    tmp_path: Path,
) -> None:
    """§M3.2: every placement records how the name was decided (mode, prefix, token, path)."""
    settings = make_settings(tmp_path)
    conn = connect(settings)
    conn.execute(
        "INSERT INTO artist (id, name, enabled, created_at, updated_at) "
        "VALUES (1, 'Artist One', 1, ?, ?)",
        (NOW, NOW),
    )
    album = tmp_path / "music" / "Artist One" / "Album One (2010)"
    album.mkdir(parents=True)
    track_path = album / "Artist One - Album One - 01 - Song One.flac"
    track_path.write_bytes(b"fLaC")
    conn.execute(
        "INSERT INTO track_ref (id, artist_id, title, filename, path, album_title, "
        "album_year, created_at, updated_at) VALUES (1, 1, 'Song One', "
        "'Artist One - Album One - 01 - Song One.flac', ?, 'Album One', 2010, ?, ?)",
        (str(track_path), NOW, NOW),
    )
    conn.execute(
        "INSERT INTO video (video_id, artist_id, track_ref_id, title, song_title, "
        "content_type, status, decision, created_at, updated_at) VALUES "
        "('aaaaaaaaaa1', 1, 1, 'Artist One - Song One', 'Song One', 'music_video', "
        "'downloaded', 'approved', ?, ?)",
        (NOW, NOW),
    )
    conn.commit()

    video = download.load_video(conn, "aaaaaaaaaa1")
    plan = download.resolve_target(settings, video)
    target = plan.directory / plan.filename
    download.record_placement(conn, video, plan, target, created=True)
    conn.commit()

    row = conn.execute("SELECT payload_json, artist_id, video_id FROM event").fetchone()
    assert row is not None
    assert row["artist_id"] == 1
    assert row["video_id"] == "aaaaaaaaaa1"
    import json

    payload = json.loads(str(row["payload_json"]))
    assert payload["mode"] == "inline"
    assert payload["track_prefix"] == "Artist One - Album One - 01 - Song One"
    assert payload["song_title"] == "Song One"
    assert payload["content_type"] == "music_video"
    assert payload["token"] == "-video"
    assert payload["final_path"].endswith(
        "Artist One - Album One - 01 - Song One - Song One-video.mp4"
    )
    assert payload["job_id"] is None
    assert payload["replaced_existing"] is True
    conn.close()


def test_remove_owned_file_deletes_partial_files_anywhere(tmp_path: Path) -> None:
    """Vibarr's own marked temps are ours wherever they are, so cleanup may delete them."""
    settings = make_settings(tmp_path)
    conn = connect(settings)
    album = settings.music_dir / "Artist One" / "Album One (2010)"
    album.mkdir(parents=True)
    part = album / ".vibarr-abcd1234.part"
    part.write_bytes(b"partial")

    result = storage.remove_owned_file(settings, conn, part, reason="orphan_part")
    assert result.deleted is True
    assert not part.exists()
    payload = conn.execute("SELECT payload_json FROM event WHERE kind = 'file_removed'").fetchone()
    assert '"rule": "partial"' in str(payload["payload_json"])
    conn.close()


def _age_part(path: Path) -> None:
    old = time.time() - storage.PART_MIN_AGE_S - 60
    os.utime(path, (old, old))


def test_cleanup_leaves_foreign_part_files_alone(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = connect(settings)
    foreign = (
        settings.music_dir / "Artist One" / "other-tool.flac.part",
        settings.musicvideos_dir / "Artist One" / "other.mp4.part",
    )
    for path in foreign:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"someone else's")
        _age_part(path)

    assert storage.cleanup_partial_files(settings, conn) == ()
    assert all(path.exists() for path in foreign)
    conn.close()


def test_cleanup_keeps_a_recent_vibarr_temp(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    album = settings.music_dir / "Artist One"
    album.mkdir(parents=True)
    part = album / ".vibarr-abcd1234.part"
    part.write_bytes(b"partial")

    storage.cleanup_partial_files(settings)
    assert part.exists()
    _age_part(part)
    storage.cleanup_partial_files(settings)
    assert not part.exists()


def test_remove_owned_file_refuses_a_foreign_part_in_the_music_share(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    part = settings.music_dir / "Artist One" / "other-tool.flac.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(b"someone else's")

    result = storage.remove_owned_file(settings, None, part, reason="orphan_part")
    assert result.deleted is False
    assert part.exists()


def test_atomic_copy_uses_a_marked_unique_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "staged.mp4"
    source.write_bytes(b"payload")
    target = tmp_path / "out" / "video.mp4"
    seen: list[Path] = []

    def boom(src: object, dst: object) -> None:
        seen.append(Path(str(src)))
        raise OSError("replace failed")

    monkeypatch.setattr(storage.os, "replace", boom)
    for _ in range(2):
        with pytest.raises(OSError):
            storage.atomic_copy(source, target)

    assert seen[0].name != seen[1].name
    assert all(storage.is_vibarr_part(path.name) for path in seen)
    assert list(target.parent.glob("*.part")) == []


def test_atomic_copy_finish_edits_the_temp_before_the_target_appears(tmp_path: Path) -> None:
    source = tmp_path / "staged.mp4"
    source.write_bytes(b"payload")
    target = tmp_path / "out" / "video.mp4"

    def finish(part: Path) -> bool:
        assert storage.is_vibarr_part(part.name)
        assert not target.exists()
        part.write_bytes(part.read_bytes() + b"+tags")
        return True

    storage.atomic_copy(source, target, finish=finish)
    assert target.read_bytes() == b"payload+tags"
    assert source.read_bytes() == b"payload"
    assert target.stat().st_mode & 0o777 == 0o644


def test_atomic_copy_discards_a_failed_finish(tmp_path: Path) -> None:
    source = tmp_path / "staged.mp4"
    source.write_bytes(b"payload")
    target = tmp_path / "video.mp4"

    def finish(part: Path) -> bool:
        part.write_bytes(b"half")
        return False

    storage.atomic_copy(source, target, finish=finish)
    assert target.read_bytes() == b"payload"


def test_atomic_copy_keeps_the_target_when_finish_raises(tmp_path: Path) -> None:
    source = tmp_path / "staged.mp4"
    source.write_bytes(b"new")
    target = tmp_path / "video.mp4"
    target.write_bytes(b"old")

    def finish(part: Path) -> bool:
        raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        storage.atomic_copy(source, target, finish=finish)
    assert target.read_bytes() == b"old"
    assert list(tmp_path.glob("*.part")) == []
