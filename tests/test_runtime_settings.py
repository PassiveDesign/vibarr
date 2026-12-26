"""Settings saved in the database, and what the track-match rule would remove (VIBARR-18 M2)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from m3_fixtures import m3_settings, seed_library
from test_track_rule import PLACED, listing, place_unmatched, run_sync

from vibarr import cli, db, download, runtime_settings, track_rule, worker
from vibarr.config import RUNTIME_FIELDS, Settings, load_settings
from vibarr.runtime_settings import SPECS, SettingsStore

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


# --------------------------------------------------------------------------- the store

#: One valid value for every runtime setting, each different from its default.
CHANGED: dict[str, object] = {
    "score_auto_accept": 90,
    "score_review_min": 40,
    "score_keywords": ["live", "demo"],
    "score_keyword_penalty": 30,
    "duration_tolerance_s": 40,
    "require_track_match": False,
    "probe_titles": False,
    "max_height": 720,
    "max_downloads_per_hour": 5,
    "concurrency": 3,
    "quiet_hours": "01:00-02:00",
    "sweep_cron": "15 4 * * *",
    "disk_warn_pct": 5,
    "backfill_depth": 12,
    "channel_search": False,
    "skip_artists_without_tracks": False,
    "score_w_source": 41,
    "score_w_channel_role": 21,
    "score_w_official_marker": 16,
    "score_w_duration_5": 21,
    "score_w_duration_10": 13,
    "score_w_duration_15": 6,
    "score_w_release_year": 6,
    "score_w_views": 6,
}


def saved_rows(conn: sqlite3.Connection) -> dict[str, object]:
    return {
        str(row["key"]): json.loads(str(row["value_json"]))
        for row in conn.execute("SELECT * FROM setting WHERE key LIKE 'config.%'")
    }


def put_row(conn: sqlite3.Connection, name: str, value_json: str) -> None:
    conn.execute(
        "INSERT INTO setting (key, value_json, updated_at) VALUES (?, ?, ?)",
        (f"config.{name}", value_json, NOW),
    )


def test_saved_values_survive_a_restart(tmp_path: Path) -> None:
    base = make_settings(tmp_path)
    conn = open_db(base)
    assert set(SPECS) == set(RUNTIME_FIELDS) == set(CHANGED)
    for name, value in CHANGED.items():
        assert Settings.model_validate({name: value}) != Settings(), name

    store = SettingsStore(base, conn)
    change = store.apply(conn, CHANGED, actor="test")

    assert change.status == "saved"
    assert set(change.changed) == set(RUNTIME_FIELDS)
    restarted = SettingsStore(base, conn)
    for name in RUNTIME_FIELDS:
        assert getattr(restarted.current(), name) == getattr(store.current(), name), name
    assert restarted.current().score_keywords == ("live", "demo")
    assert restarted.problems == ()
    conn.close()


def test_no_saved_row_means_the_default(tmp_path: Path) -> None:
    base = make_settings(tmp_path)
    conn = open_db(base)
    store = SettingsStore(base, conn)
    assert store.current() == base
    assert saved_rows(conn) == {}
    assert db.migrate(base.db_path) == []

    form = {entry["name"]: entry["value"] for entry in store.describe()}
    assert store.apply(conn, form, actor="test").status == "saved"
    assert saved_rows(conn) == {}

    store.apply(conn, {"concurrency": 3}, actor="test")
    assert saved_rows(conn) == {"config.concurrency": 3}
    store.apply(conn, {"concurrency": None}, actor="test")
    assert saved_rows(conn) == {}
    assert store.current().concurrency == 2
    conn.close()


def test_a_bad_saved_row_is_ignored_and_reported(tmp_path: Path) -> None:
    base = make_settings(tmp_path)
    conn = open_db(base)

    put_row(conn, "concurrency", "99")
    store = SettingsStore(base, conn)
    assert store.current().concurrency == 2
    assert store.problems == ("concurrency: must be 1–4",)

    conn.execute("DELETE FROM setting")
    put_row(conn, "score_review_min", "70")
    put_row(conn, "score_auto_accept", "60")
    store = SettingsStore(base, conn)
    assert (store.current().score_review_min, store.current().score_auto_accept) == (50, 80)
    assert len(store.problems) == 1

    conn.execute("DELETE FROM setting")
    put_row(conn, "require_track_match", "{broken")
    store = SettingsStore(base, conn)
    assert store.current().require_track_match is False
    assert store.problems == ("require_track_match: is unreadable",)
    conn.close()


def test_the_environment_wins_and_is_not_overwritten(tmp_path: Path) -> None:
    conn = open_db(make_settings(tmp_path))
    put_row(conn, "score_auto_accept", "70")
    base = make_settings(tmp_path, VIBARR_SCORE_AUTO_ACCEPT="90")

    store = SettingsStore(base, conn)
    assert store.current().score_auto_accept == 90
    change = store.apply(conn, {"score_auto_accept": 75}, actor="test")
    assert change.status == "invalid"
    assert "VIBARR_SCORE_AUTO_ACCEPT" in change.errors["score_auto_accept"]
    store.apply(conn, {"concurrency": 3}, actor="test")
    assert saved_rows(conn)["config.score_auto_accept"] == 70

    assert SettingsStore(make_settings(tmp_path), conn).current().score_auto_accept == 70
    conn.close()


def test_a_hidden_threshold_stays_saved_through_a_conflict(tmp_path: Path) -> None:
    conn = open_db(make_settings(tmp_path))
    put_row(conn, "score_auto_accept", "95")
    put_row(conn, "score_review_min", "92")
    base = make_settings(tmp_path, VIBARR_SCORE_AUTO_ACCEPT="90")

    store = SettingsStore(base, conn)
    assert store.current().score_review_min == 50
    store.apply(conn, {"concurrency": 3}, actor="test")

    assert saved_rows(conn) == {"config.score_auto_accept": 95, "config.concurrency": 3}
    conn.close()


def test_all_changes_are_saved_or_none(tmp_path: Path) -> None:
    base = make_settings(tmp_path)
    conn = open_db(base)
    store = SettingsStore(base, conn)

    change = store.apply(conn, {"max_height": 720, "concurrency": 9}, actor="test")
    assert (change.status, set(change.errors)) == ("invalid", {"concurrency"})
    change = store.apply(conn, {"score_review_min": 85}, actor="test")
    assert (change.status, set(change.errors)) == ("invalid", {"score_review_min"})
    change = store.apply(conn, {"port": 1}, actor="test")
    assert change.errors == {"port": "unknown setting"}

    assert saved_rows(conn) == {}
    assert store.current() == base
    assert conn.execute("SELECT COUNT(*) FROM event").fetchone()[0] == 0
    conn.close()


def test_an_env_rule_off_is_remembered(tmp_path: Path) -> None:
    conn = open_db(make_settings(tmp_path))
    off = make_settings(tmp_path, VIBARR_REQUIRE_TRACK_MATCH="false")

    assert SettingsStore(off, conn).current().require_track_match is False

    later = SettingsStore(make_settings(tmp_path), conn)
    assert later.current().require_track_match is False
    conn.close()


# --------------------------------------------------------------------------- live settings


def wait_for(condition: Callable[[], bool], seconds: float = 10.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


def test_the_pool_uses_changed_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = m3_settings(tmp_path)
    conn = open_db(base)
    for index in range(4):
        seed_library(
            conn,
            base,
            video_id=f"aaaaaaaaa{index:02d}",
            song_title=f"Song {index}",
            track_filename=f"track {index}.flac",
        )
    store = SettingsStore(base, conn)
    store.apply(conn, {"quiet_hours": "00:00-12:00", "concurrency": 1}, actor="test")
    release = threading.Event()
    started: list[str] = []

    def blocking(
        settings: Settings, job_id: int, video_id: str, **kwargs: object
    ) -> SimpleNamespace:
        started.append(video_id)
        release.wait(20)
        return SimpleNamespace(outcome="failed")

    monkeypatch.setattr(download, "_run_claimed_job", blocking)
    download.enqueue_download_jobs(conn, download.downloadable_videos(conn))
    moment = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
    pool = download.DownloadPool(
        base, poll_interval_s=0.02, clock=lambda: moment, current=store.current
    )
    pool.start()
    try:
        time.sleep(0.3)
        assert started == []

        store.apply(conn, {"quiet_hours": ""}, actor="test")
        wait_for(lambda: len(started) == 1)
        time.sleep(0.3)
        assert len(started) == 1

        store.apply(conn, {"concurrency": 3}, actor="test")
        wait_for(lambda: len(started) == 3)
        time.sleep(0.3)
        assert len(started) == 3
    finally:
        release.set()
        conn.execute("UPDATE job SET state = 'done'")
        pool.stop()
        conn.close()


def test_the_worker_uses_changed_settings(tmp_path: Path) -> None:
    base = make_settings(tmp_path)
    conn = open_db(base)
    store = SettingsStore(base, conn)
    seen: list[int] = []

    def record(
        settings: Settings, job_conn: sqlite3.Connection, payload: Mapping[str, object]
    ) -> None:
        seen.append(settings.backfill_depth)

    thread = worker.Worker(
        base, poll_interval_s=0.02, handlers={"discover": record}, current=store.current
    )
    thread.start()
    try:
        worker.enqueue(conn, "discover", {})
        wait_for(lambda: len(seen) == 1)
        store.apply(conn, {"backfill_depth": 7}, actor="test")
        worker.enqueue(conn, "discover", {})
        wait_for(lambda: len(seen) == 2)
    finally:
        thread.stop()
        conn.close()
    assert seen == [30, 7]


def test_a_worker_job_uses_settings_saved_before_it_was_claimed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = make_settings(tmp_path)
    conn = open_db(base)
    store = SettingsStore(base, conn)
    claim_next = worker.claim_next
    seen: list[int] = []
    queued: list[int] = []

    def save_then_claim(
        job_conn: sqlite3.Connection, *, types: tuple[str, ...] | None = None
    ) -> sqlite3.Row | None:
        # The save and the new job arrive after the worker's pass has begun.
        if not queued:
            store.apply(job_conn, {"backfill_depth": 7}, actor="test")
            queued.append(worker.enqueue(job_conn, "discover", {}))
        return claim_next(job_conn, types=types)

    def record(
        settings: Settings, job_conn: sqlite3.Connection, payload: Mapping[str, object]
    ) -> None:
        seen.append(settings.backfill_depth)

    monkeypatch.setattr(worker, "claim_next", save_then_claim)
    thread = worker.Worker(
        base, poll_interval_s=0.02, handlers={"discover": record}, current=store.current
    )
    thread.start()
    try:
        wait_for(lambda: len(seen) == 1)
    finally:
        thread.stop()
        conn.close()
    assert seen == [7]


def test_a_download_uses_settings_saved_before_it_was_claimed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = m3_settings(tmp_path)
    conn = open_db(base)
    seed_library(conn, base, video_id="aaaaaaaaa00")
    store = SettingsStore(base, conn)
    claim = download._claimed_download_jobs
    seen: list[int] = []

    def save_then_claim(job_conn: sqlite3.Connection, limit: int) -> list[tuple[int, str]]:
        store.apply(job_conn, {"backfill_depth": 7}, actor="test")
        return claim(job_conn, limit)

    def record(settings: Settings, job_id: int, video_id: str, **kwargs: object) -> SimpleNamespace:
        seen.append(settings.backfill_depth)
        return SimpleNamespace(outcome="failed")

    monkeypatch.setattr(download, "_claimed_download_jobs", save_then_claim)
    monkeypatch.setattr(download, "_run_claimed_job", record)
    download.enqueue_download_jobs(conn, download.downloadable_videos(conn))
    pool = download.DownloadPool(base, poll_interval_s=0.02, current=store.current)
    pool.start()
    try:
        wait_for(lambda: len(seen) == 1)
    finally:
        conn.execute("UPDATE job SET state = 'done'")
        pool.stop()
        conn.close()
    assert seen == [7]


def test_cli_commands_use_saved_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIBARR_DB_PATH", str(tmp_path / "config" / "vibarr.db"))
    monkeypatch.setenv("VIBARR_MUSICVIDEOS_DIR", str(tmp_path / "musicvideos"))
    monkeypatch.delenv("VIBARR_BACKFILL_DEPTH", raising=False)
    received: list[int] = []

    def fake(settings: Settings, artist_ids: object, limit: object) -> int:
        received.append(settings.backfill_depth)
        return 0

    monkeypatch.setattr(cli, "_discover", fake)

    assert cli.main(["discover"]) == 0
    base = make_settings(tmp_path)
    assert not base.db_path.exists()
    conn = open_db(base)
    put_row(conn, "backfill_depth", "7")
    conn.close()
    assert cli.main(["discover"]) == 0
    assert received == [30, 7]

    def locked(*args: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(runtime_settings, "_load", locked)
    with pytest.raises(sqlite3.OperationalError):
        cli.main(["discover"])
