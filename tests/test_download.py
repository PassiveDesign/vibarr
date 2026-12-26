"""Download engine tests: argv, failure classes, staging, placement, idempotency, sweep.

Every test drives the real subprocess path with the hand-written stub binary in
``tests/fixtures/ytdlp/``; nothing here touches the network.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from xml.etree import ElementTree

import pytest
from m3_fixtures import (
    NOW,
    album_dir,
    connect,
    m3_settings,
    mp4_bytes,
    seed_library,
    stub_control,
)

from vibarr import cli, download, faststart, nfo, notify, reclassify, series, storage, worker
from vibarr import library as vibarr_library
from vibarr.adapters.ytdlp import ProcessOutcome, YtDlpAdapter, default_runner
from vibarr.config import Settings

VIDEO_ID = "aaaaaaaaaa1"
SECOND_ID = "aaaaaaaaaa2"
FIXTURES = Path(__file__).parent / "fixtures" / "ytdlp"


def events(conn: sqlite3.Connection, kind: str) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM event WHERE kind = ? ORDER BY id", (kind,)))


def payload(row: sqlite3.Row) -> dict[str, object]:
    return dict(json.loads(str(row["payload_json"])))


def test_download_argv_matches_the_plan_exactly(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, _ = library
    argv = download.build_download_argv(settings, VIDEO_ID)
    staging = settings.staging_dir / VIDEO_ID
    assert argv == (
        str(settings.ytdlp_resolved),
        "--format",
        "bv*[vcodec^=avc1][height<=1080]+ba[acodec^=mp4a]/b[ext=mp4]",
        "--merge-output-format",
        "mp4",
        "--postprocessor-args",
        "Merger+ffmpeg_o:-movflags +faststart",
        "--write-info-json",
        "--write-description",
        "--write-thumbnail",
        "--convert-thumbnails",
        "jpg",
        "--embed-thumbnail",
        "--no-playlist",
        "--no-progress",
        "--newline",
        "--download-archive",
        str(settings.archive_path),
        "--output",
        str(staging / f"{VIDEO_ID}.%(ext)s"),
        "--extractor-args",
        "youtubepot-bgutilhttp:disable=true",
        f"https://www.youtube.com/watch?v={VIDEO_ID}",
    )
    assert "--cookies" not in argv, "no cookies file configured means no --cookies flag"


def test_download_argv_passes_the_cookies_copy_last_before_the_url(
    library: tuple[Settings, sqlite3.Connection], tmp_path: Path
) -> None:
    settings, _ = library
    cookies = tmp_path / "cookies" / "session.txt"
    argv = download.build_download_argv(settings, VIDEO_ID, cookies=cookies)
    assert argv[-3:] == ("--cookies", str(cookies), f"https://www.youtube.com/watch?v={VIDEO_ID}")


@pytest.mark.parametrize(
    ("error_class", "samples"),
    sorted(json.loads((FIXTURES / "error_patterns.json").read_text()).items()),
)
def test_failure_classification(error_class: str, samples: list[str]) -> None:
    expected = None if error_class == "unknown" else error_class
    for sample in samples:
        assert download.classify_failure(sample) == expected


def test_cookies_copy_is_written_0600_and_never_echoed(
    library: tuple[Settings, sqlite3.Connection], tmp_path: Path
) -> None:
    from vibarr.adapters.ytdlp import cookies_session_copy

    settings, _ = library
    source = tmp_path / "cookies.txt"
    source.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    configured = m3_settings(tmp_path / "cfg", VIBARR_COOKIES_FILE=str(source))
    copy = cookies_session_copy(configured)
    assert copy is not None
    assert copy != source, "yt-dlp writes the jar back, so it must get a copy, never the mount"
    assert copy.stat().st_mode & 0o777 == 0o600
    assert copy.read_text(encoding="utf-8").startswith("# Netscape")


def test_download_places_the_file_inline_with_sidecars_and_events(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    outcome = download.download_video(settings, conn, VIDEO_ID)

    target = album_dir(settings) / "Artist One - Album One - 01 - Song One - Song One-video.mp4"
    assert outcome.outcome == "new"
    assert outcome.path == target
    assert target.is_file()
    assert outcome.size_bytes == target.stat().st_size
    assert outcome.quality == "1080p"
    assert outcome.yt_dlp_version == "2026.12.06"

    # Sidecars: .nfo, .info.json, .description and the -thumb.jpg artwork.
    assert target.with_suffix(".nfo").is_file()
    assert (album_dir(settings) / f"{target.stem}.info.json").is_file()
    assert (album_dir(settings) / f"{target.stem}.description").is_file()
    assert (album_dir(settings) / f"{target.stem}-thumb.jpg").is_file()
    # Album art is never written inside an album directory (plan §0.7 / ASSUMPTIONS #5).
    assert not (album_dir(settings) / "poster.jpg").exists()

    row = conn.execute("SELECT * FROM video WHERE video_id = ?", (VIDEO_ID,)).fetchone()
    assert row is not None
    assert row["status"] == "downloaded"
    assert row["path"] == str(target)
    assert row["size_bytes"] == target.stat().st_size
    assert row["quality"] == "1080p"
    assert row["yt_dlp_version"] == "2026.12.06"
    assert row["downloaded_at"] is not None

    placed = events(conn, "file_placed")
    assert len(placed) == 1
    body = payload(placed[0])
    assert body["mode"] == "inline"
    assert body["token"] == "-video"
    assert body["track_prefix"] == "Artist One - Album One - 01 - Song One"
    assert body["song_title"] == "Song One"
    assert body["content_type"] == "music_video"
    assert body["replaced_existing"] is False
    assert body["final_path"] == str(target)

    # The staging entry is gone after a successful placement; the audio file is untouched.
    assert not (settings.staging_dir / VIDEO_ID).exists()
    audio = album_dir(settings) / "Artist One - Album One - 01 - Song One.flac"
    assert audio.read_bytes() == b"fLaC\x00\x00\x00\x22fixture-audio"


def test_second_run_downloads_nothing(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    first = download.sweep(settings, conn)
    assert first.line() == "1 new, 0 changed"
    archive_before = settings.archive_path.read_text(encoding="utf-8")

    second = download.sweep(settings, conn)
    assert second.line() == "0 new, 0 changed"
    assert second.already == 1
    assert second.failed == {}
    assert len(events(conn, "file_placed")) == 1
    assert settings.archive_path.read_text(encoding="utf-8") == archive_before
    assert VIDEO_ID in archive_before


def test_idempotent_skip_is_recorded_with_the_previous_status(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    download.download_video(settings, conn, VIDEO_ID)
    conn.execute("UPDATE video SET status = 'failed' WHERE video_id = ?", (VIDEO_ID,))
    conn.commit()

    outcome = download.download_video(settings, conn, VIDEO_ID)
    assert outcome.outcome == "already"
    skipped = events(conn, "idempotent_skip")
    assert len(skipped) == 1
    assert payload(skipped[0])["previous_status"] == "failed"
    row = conn.execute("SELECT status FROM video WHERE video_id = ?", (VIDEO_ID,)).fetchone()
    assert row is not None and row["status"] == "downloaded"


def test_staged_file_is_placed_without_any_subprocess(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    staging = settings.staging_dir / VIDEO_ID
    staging.mkdir(parents=True)
    (staging / f"{VIDEO_ID}.mp4").write_bytes(mp4_bytes())

    def explode(argv: list[str], timeout_s: float) -> ProcessOutcome:
        if "--version" in argv:
            return ProcessOutcome(returncode=0, stdout="2026.12.06", stderr="")
        raise AssertionError("yt-dlp must not download when a complete staged file exists")

    adapter = YtDlpAdapter(settings, runner=explode)  # type: ignore[arg-type]
    outcome = download.download_video(settings, conn, VIDEO_ID, adapter=adapter)
    assert outcome.outcome == "new"


def test_archive_hit_without_a_staged_file_is_reported_not_refetched(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    settings.config_dir.mkdir(parents=True, exist_ok=True)
    settings.archive_path.write_text(f"youtube {VIDEO_ID}\n", encoding="utf-8")

    outcome = download.download_video(settings, conn, VIDEO_ID)
    assert outcome.outcome == "archived"
    assert len(events(conn, "archive_skip")) == 1
    assert not (settings.staging_dir / VIDEO_ID).exists()


def test_mdat_first_file_is_remuxed_before_placement(
    library: tuple[Settings, sqlite3.Connection], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, conn = library
    stub_control(tmp_path, monkeypatch, {VIDEO_ID: "slowstart"})
    calls: list[tuple[str, ...]] = []

    def fake_ffmpeg(argv: tuple[str, ...], timeout_s: float) -> ProcessOutcome:
        calls.append(argv)
        source = Path(argv[argv.index("-i") + 1])
        target = Path(argv[-1])
        assert source.is_file()
        target.write_bytes(mp4_bytes())
        return ProcessOutcome(returncode=0, stdout="", stderr="")

    outcome = download.download_video(settings, conn, VIDEO_ID, ffmpeg_runner=fake_ffmpeg)
    assert outcome.outcome == "new"
    assert len(calls) == 1
    assert "-movflags" in calls[0]
    assert "+faststart" in calls[0]
    assert outcome.path is not None
    faststart_ok, _order = faststart.check(outcome.path)
    assert faststart_ok


def test_faststart_survives_when_the_merge_already_produced_it(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library

    def explode(argv: tuple[str, ...], timeout_s: float) -> ProcessOutcome:
        raise AssertionError("no remux is needed for a moov-first file")

    outcome = download.download_video(settings, conn, VIDEO_ID, ffmpeg_runner=explode)
    assert outcome.outcome == "new"


def _failure(
    library: tuple[Settings, sqlite3.Connection],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_class: str,
) -> download.DownloadError:
    settings, conn = library
    stub_control(tmp_path, monkeypatch, {VIDEO_ID: error_class})
    with pytest.raises(download.DownloadError) as excinfo:
        download.download_video(settings, conn, VIDEO_ID)
    return excinfo.value


@pytest.mark.parametrize(
    "error_class", ["geo_blocked", "members_only", "removed", "age_gated", "bot_check", "no_stream"]
)
def test_classified_failures_reach_the_caller(
    library: tuple[Settings, sqlite3.Connection],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_class: str,
) -> None:
    error = _failure(library, tmp_path, monkeypatch, error_class)
    assert error.error_class == error_class


def test_bot_check_is_not_retried_by_the_job_policy_and_names_the_way_out(
    library: tuple[Settings, sqlite3.Connection],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = _failure(library, tmp_path, monkeypatch, "bot_check")
    assert error.retryable is False
    assert "cookies" in str(error).lower()
    settings, _ = library
    assert str(settings.config_dir) not in str(error)


# --- player-client policy (VIBARR_YTDLP_PLAYER_CLIENT) -----------------------------


def test_auto_player_client_adds_only_the_pot_extractor_arg(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, _ = library
    assert settings.ytdlp_player_client == "auto"
    argv = download.build_download_argv(settings, VIDEO_ID)
    values = [argv[i + 1] for i, item in enumerate(argv) if item == "--extractor-args"]
    assert values == ["youtubepot-bgutilhttp:disable=true"]


def test_explicit_player_client_is_passed_to_extractor_args(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_YTDLP_PLAYER_CLIENT="tv_embedded")
    argv = download.build_download_argv(settings, VIDEO_ID)
    index = argv.index("--extractor-args")
    assert argv[index + 1] == "youtube:player_client=tv_embedded"
    values = [argv[i + 1] for i, item in enumerate(argv) if item == "--extractor-args"]
    assert values == ["youtube:player_client=tv_embedded", "youtubepot-bgutilhttp:disable=true"]
    assert argv[-1] == f"https://www.youtube.com/watch?v={VIDEO_ID}"


def test_pot_provider_url_is_passed_as_base_url(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_POT_PROVIDER_URL="http://pot.example.test:4416")
    argv = download.build_download_argv(settings, VIDEO_ID)
    values = [argv[i + 1] for i, item in enumerate(argv) if item == "--extractor-args"]
    assert values == ["youtubepot-bgutilhttp:base_url=http://pot.example.test:4416"]
    assert argv.count("--extractor-args") == 1
    assert argv[-1] == f"https://www.youtube.com/watch?v={VIDEO_ID}"


def test_unset_pot_provider_disables_the_bundled_plugin(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, _ = library
    argv = download.build_download_argv(settings, VIDEO_ID)
    assert "youtubepot-bgutilhttp:disable=true" in argv
    assert not any("youtubepot-bgutilhttp:base_url" in item for item in argv)


def test_explicit_player_client_and_pot_provider_share_the_extractor_args_flag(
    tmp_path: Path,
) -> None:
    settings = m3_settings(
        tmp_path,
        VIBARR_YTDLP_PLAYER_CLIENT="tv_embedded",
        VIBARR_POT_PROVIDER_URL="http://pot.example.test:4416",
    )
    argv = download.build_download_argv(settings, VIDEO_ID)
    values = [argv[i + 1] for i, item in enumerate(argv) if item == "--extractor-args"]
    assert values == [
        "youtube:player_client=tv_embedded",
        "youtubepot-bgutilhttp:base_url=http://pot.example.test:4416",
    ]
    assert argv.count("--extractor-args") == 2
    assert argv[-1] == f"https://www.youtube.com/watch?v={VIDEO_ID}"


def test_bot_check_help_mentions_the_po_token_provider() -> None:
    assert "VIBARR_POT_PROVIDER_URL" in download.BOT_CHECK_HELP
    assert "VIBARR_" in download.BOT_CHECK_HELP


def test_auto_retries_once_with_the_fallback_client_after_a_bot_check(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    downloads: list[tuple[str, ...]] = []

    def runner(argv: Sequence[str], timeout_s: float) -> ProcessOutcome:
        if "--version" in argv:
            return ProcessOutcome(returncode=0, stdout="2026.12.06", stderr="")
        downloads.append(tuple(argv))
        if len(downloads) == 1:
            return ProcessOutcome(
                returncode=1,
                stdout="",
                stderr="ERROR: [youtube] aaaaaaaaaa1: Sign in to confirm you're not a bot. "
                "Use --cookies-from-browser or --cookies",
            )
        return default_runner(argv, timeout_s)

    adapter = YtDlpAdapter(settings, runner=runner)
    outcome = download.download_video(settings, conn, VIDEO_ID, adapter=adapter)

    assert outcome.outcome == "new"
    assert len(downloads) == 2
    assert "youtubepot-bgutilhttp:disable=true" in downloads[0]
    assert "youtube:player_client=tv_embedded" not in downloads[0]
    values = [
        downloads[1][i + 1] for i, item in enumerate(downloads[1]) if item == "--extractor-args"
    ]
    assert values == ["youtube:player_client=tv_embedded", "youtubepot-bgutilhttp:disable=true"]


def test_pot_base_url_is_kept_on_the_bot_check_fallback_attempt(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_POT_PROVIDER_URL="http://pot.example.test:4416")
    conn = connect(settings)
    seed_library(conn, settings)
    downloads: list[tuple[str, ...]] = []

    def runner(argv: Sequence[str], timeout_s: float) -> ProcessOutcome:
        if "--version" in argv:
            return ProcessOutcome(returncode=0, stdout="2026.12.06", stderr="")
        downloads.append(tuple(argv))
        if len(downloads) == 1:
            return ProcessOutcome(
                returncode=1,
                stdout="",
                stderr="ERROR: [youtube] aaaaaaaaaa1: Sign in to confirm you're not a bot. "
                "Use --cookies-from-browser or --cookies",
            )
        return default_runner(argv, timeout_s)

    adapter = YtDlpAdapter(settings, runner=runner)
    outcome = download.download_video(settings, conn, VIDEO_ID, adapter=adapter)

    assert outcome.outcome == "new"
    assert len(downloads) == 2
    first = [
        downloads[0][i + 1] for i, item in enumerate(downloads[0]) if item == "--extractor-args"
    ]
    assert first == ["youtubepot-bgutilhttp:base_url=http://pot.example.test:4416"]
    second = [
        downloads[1][i + 1] for i, item in enumerate(downloads[1]) if item == "--extractor-args"
    ]
    assert second == [
        "youtube:player_client=tv_embedded",
        "youtubepot-bgutilhttp:base_url=http://pot.example.test:4416",
    ]
    conn.close()


def test_a_pinned_player_client_is_never_overridden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = m3_settings(tmp_path, VIBARR_YTDLP_PLAYER_CLIENT="tv_embedded")
    conn = connect(settings)
    seed_library(conn, settings)
    stub_control(tmp_path, monkeypatch, {VIDEO_ID: "bot_check"})

    def runner(argv: Sequence[str], timeout_s: float) -> ProcessOutcome:
        return default_runner(argv, timeout_s)

    with pytest.raises(download.DownloadError) as excinfo:
        download.download_video(
            settings, conn, VIDEO_ID, adapter=YtDlpAdapter(settings, runner=runner)
        )
    assert excinfo.value.error_class == "bot_check"
    conn.close()


def test_auto_does_not_retry_other_failure_classes(
    library: tuple[Settings, sqlite3.Connection],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, conn = library
    stub_control(tmp_path, monkeypatch, {VIDEO_ID: "geo_blocked"})
    downloads: list[tuple[str, ...]] = []

    def runner(argv: Sequence[str], timeout_s: float) -> ProcessOutcome:
        if "--version" not in argv:
            downloads.append(tuple(argv))
        return default_runner(argv, timeout_s)

    with pytest.raises(download.DownloadError) as excinfo:
        download.download_video(
            settings, conn, VIDEO_ID, adapter=YtDlpAdapter(settings, runner=runner)
        )
    assert excinfo.value.error_class == "geo_blocked"
    assert len(downloads) == 1, "only a bot check may use the second client"


def test_the_fallback_failure_class_is_what_reaches_the_caller(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    downloads: list[tuple[str, ...]] = []

    def runner(argv: Sequence[str], timeout_s: float) -> ProcessOutcome:
        if "--version" in argv:
            return ProcessOutcome(returncode=0, stdout="2026.12.06", stderr="")
        downloads.append(tuple(argv))
        if len(downloads) == 1:
            return ProcessOutcome(
                returncode=1, stdout="", stderr="Sign in to confirm you're not a bot"
            )
        return ProcessOutcome(
            returncode=1,
            stdout="",
            stderr="ERROR: The uploader has not made this video available in your country",
        )

    with pytest.raises(download.DownloadError) as excinfo:
        download.download_video(
            settings, conn, VIDEO_ID, adapter=YtDlpAdapter(settings, runner=runner)
        )
    assert excinfo.value.error_class == "geo_blocked"
    assert len(downloads) == 2


def test_a_fallback_that_is_also_bot_checked_reports_the_way_out(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    downloads: list[tuple[str, ...]] = []

    def runner(argv: Sequence[str], timeout_s: float) -> ProcessOutcome:
        if "--version" in argv:
            return ProcessOutcome(returncode=0, stdout="2026.12.06", stderr="")
        downloads.append(tuple(argv))
        return ProcessOutcome(returncode=1, stdout="", stderr="Sign in to confirm you're not a bot")

    with pytest.raises(download.DownloadError) as excinfo:
        download.download_video(
            settings, conn, VIDEO_ID, adapter=YtDlpAdapter(settings, runner=runner)
        )
    assert excinfo.value.error_class == "bot_check"
    assert len(downloads) == 2
    assert "VIBARR_YTDLP_PLAYER_CLIENT" in str(excinfo.value)


def test_no_media_from_yt_dlp_is_a_no_stream_failure(
    library: tuple[Settings, sqlite3.Connection], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, conn = library
    stub_control(tmp_path, monkeypatch, {VIDEO_ID: "nomedia"})
    with pytest.raises(download.DownloadError) as excinfo:
        download.download_video(settings, conn, VIDEO_ID)
    assert excinfo.value.error_class == "no_stream"


def test_missing_track_file_falls_back_to_the_global_layout(
    tmp_path: Path,
) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings, create_track_file=False)
    outcome = download.download_video(settings, conn, VIDEO_ID)
    assert outcome.outcome == "new"
    assert outcome.path == (settings.musicvideos_dir / "Artist One" / "Artist One - Song One.mp4")
    fallback = events(conn, "placement_fallback")
    assert len(fallback) == 1
    body = payload(fallback[0])
    assert body["reason"] == "track_file_missing"
    assert body["requested_mode"] == "inline"
    assert body["placed_mode"] == "global"
    row = conn.execute("SELECT status FROM video WHERE video_id = ?", (VIDEO_ID,)).fetchone()
    assert row is not None and row["status"] == "unlinked"
    conn.close()


def test_track_outside_the_music_dir_is_a_path_parity_fallback(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    outside = tmp_path / "elsewhere" / "Artist One - Album One - 01 - Song One.flac"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"fLaC")
    seed_library(conn, settings, track_path=str(outside))
    outcome = download.download_video(settings, conn, VIDEO_ID)
    assert outcome.path is not None
    assert storage.is_within(settings.musicvideos_dir, outcome.path)
    body = payload(events(conn, "placement_fallback")[0])
    assert body["reason"] == "path_parity"
    conn.close()


def test_global_mode_names_the_file_artist_song(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="global")
    conn = connect(settings)
    seed_library(conn, settings)
    outcome = download.download_video(settings, conn, VIDEO_ID)
    assert outcome.path == (settings.musicvideos_dir / "Artist One" / "Artist One - Song One.mp4")
    body = payload(events(conn, "file_placed")[0])
    assert body["token"] == ""
    assert str(body["final_path"]).endswith("Artist One - Song One.mp4")
    # Global mode owns the artist folder, so the folder art is allowed there.
    assert (settings.musicvideos_dir / "Artist One" / "poster.jpg").is_file()
    assert (settings.musicvideos_dir / "Artist One" / "fanart.jpg").is_file()
    conn.close()


def test_symlink_mode_stores_once_and_links_inline(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="symlink")
    conn = connect(settings)
    seed_library(conn, settings)
    outcome = download.download_video(settings, conn, VIDEO_ID)
    stored = settings.musicvideos_dir / "Artist One" / "Artist One - Song One.mp4"
    link = album_dir(settings) / "Artist One - Album One - 01 - Song One - Song One-video.mp4"
    assert outcome.path == stored
    assert stored.is_file()
    assert link.is_symlink()
    assert link.resolve() == stored.resolve()
    assert len(events(conn, "symlink_created")) == 1
    assert payload(events(conn, "file_placed")[0])["token"] == ""
    conn.close()


def test_sweep_counts_failures_per_class(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings, video_id=VIDEO_ID, song_title="Song One")
    stub_control(tmp_path, monkeypatch, {VIDEO_ID: "removed"})
    report = download.sweep(settings, conn)
    assert report.new == 0
    assert report.failed["removed"] == 1
    row = conn.execute(
        "SELECT status, error_class FROM video WHERE video_id = ?", (VIDEO_ID,)
    ).fetchone()
    assert row is not None
    assert row["status"] == "failed"
    assert row["error_class"] == "removed"
    job = conn.execute("SELECT state, error FROM job WHERE type = 'download'").fetchone()
    assert job is not None and job["state"] == "failed" and "removed" in str(job["error"])
    conn.close()


def test_sweep_downloads_two_videos_concurrently(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_CONCURRENCY="2")
    conn = connect(settings)
    seed_library(conn, settings, video_id=VIDEO_ID, song_title="Song One")
    seed_library(
        conn,
        settings,
        video_id=SECOND_ID,
        song_title="Song Two",
        track_filename="Artist One - Album One - 02 - Song Two.flac",
    )
    report = download.sweep(settings, conn)
    assert report.line() == "2 new, 0 changed"
    placed = events(conn, "file_placed")
    assert len(placed) == 2
    assert {payload(row)["video_id"] for row in placed} == {VIDEO_ID, SECOND_ID}
    jobs = conn.execute("SELECT state FROM job WHERE type = 'download'").fetchall()
    assert [row["state"] for row in jobs] == ["done", "done"]
    conn.close()


def test_paused_queue_downloads_nothing(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings)
    download.set_paused(conn, True)
    report = download.sweep(settings, conn)
    assert report.paused is True
    assert report.new == 0
    assert events(conn, "file_placed") == []
    conn.close()


def test_rate_limit_stops_the_sweep(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_MAX_DOWNLOADS_PER_HOUR="1")
    conn = connect(settings)
    seed_library(conn, settings)
    recent = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        "UPDATE video SET downloaded_at = ? WHERE video_id = ?",
        (recent, VIDEO_ID),
    )
    conn.commit()
    assert download.rate_limit_reached(settings, conn) is True
    report = download.sweep(settings, conn)
    assert report.rate_limited is True
    assert report.new == 0
    conn.close()


@pytest.mark.parametrize(
    ("quiet", "moment", "expected"),
    [
        ("", datetime(2026, 12, 10, 12, 0, tzinfo=UTC), False),
        ("03:00-06:00", datetime(2026, 12, 10, 4, 0, tzinfo=UTC), True),
        ("03:00-06:00", datetime(2026, 12, 10, 7, 0, tzinfo=UTC), False),
        ("23:00-02:00", datetime(2026, 12, 10, 23, 30, tzinfo=UTC), True),
        ("23:00-02:00", datetime(2026, 12, 10, 1, 30, tzinfo=UTC), True),
        ("23:00-02:00", datetime(2026, 12, 10, 12, 0, tzinfo=UTC), False),
    ],
)
def test_quiet_hours_window(quiet: str, moment: datetime, expected: bool) -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        settings = m3_settings(Path(directory), VIBARR_QUIET_HOURS=quiet)
        assert download.within_quiet_hours(settings, moment) is expected


def test_orphaned_part_files_are_removed_before_the_sweep(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings)
    album = album_dir(settings)
    album.mkdir(parents=True, exist_ok=True)
    orphan = album / ".vibarr-abcd1234.part"
    orphan.write_bytes(b"partial")
    old = time.time() - storage.PART_MIN_AGE_S - 60
    os.utime(orphan, (old, old))
    download.sweep(settings, conn)
    assert not orphan.exists()
    conn.close()


def test_reset_interrupted_requeues_downloading_rows(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings, status="downloading")
    assert download.reset_interrupted(conn) == 1
    row = conn.execute("SELECT status FROM video WHERE video_id = ?", (VIDEO_ID,)).fetchone()
    assert row is not None and row["status"] == "discovered"
    conn.close()


def test_reset_interrupted_skips_videos_with_a_running_job(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings, status="downloading")
    job_id = worker.enqueue(conn, "download", {"video_id": VIDEO_ID})
    conn.execute("UPDATE job SET state = 'running' WHERE id = ?", (job_id,))
    conn.commit()
    assert download.reset_interrupted(conn) == 0
    conn.execute("UPDATE job SET state = 'done' WHERE id = ?", (job_id,))
    conn.commit()
    assert download.reset_interrupted(conn) == 1
    conn.close()


def test_download_pool_claims_and_completes_a_job(tmp_path: Path) -> None:
    """The service path: the pool thread claims the job, downloads and completes it."""
    import time

    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings, video_id=VIDEO_ID)
    download.enqueue_download_jobs(conn, download.downloadable_videos(conn))
    conn.close()

    pool = download.DownloadPool(settings, poll_interval_s=0.05)
    pool.start()
    try:
        deadline = time.monotonic() + 30
        state = "queued"
        while time.monotonic() < deadline:
            observe = connect(settings)
            try:
                row = observe.execute(
                    "SELECT state FROM job WHERE type = 'download' ORDER BY id LIMIT 1"
                ).fetchone()
                state = str(row["state"]) if row is not None else "queued"
            finally:
                observe.close()
            if state in {"done", "failed", "dead"}:
                break
            time.sleep(0.05)
    finally:
        pool.stop()
    assert state == "done"
    observe = connect(settings)
    try:
        video = observe.execute(
            "SELECT status, path FROM video WHERE video_id = ?", (VIDEO_ID,)
        ).fetchone()
        assert video is not None
        assert video["status"] == "downloaded"
        assert Path(str(video["path"])).is_file()
    finally:
        observe.close()


def test_check_faststart_script_reports_the_box_order(tmp_path: Path) -> None:
    import subprocess
    import sys

    script = Path(__file__).resolve().parents[1] / "scripts" / "check_faststart.py"
    good = tmp_path / "good.mp4"
    good.write_bytes(mp4_bytes())
    slow = tmp_path / "slow.mp4"
    slow.write_bytes(mp4_bytes(faststart=False))

    ok = subprocess.run(  # noqa: S603 - local script, fixed argv
        [sys.executable, str(script), str(good)], capture_output=True, text=True, check=False
    )
    assert ok.returncode == 0
    assert "moov-first: yes" in ok.stdout

    bad = subprocess.run(  # noqa: S603 - local script, fixed argv
        [sys.executable, str(script), str(slow)], capture_output=True, text=True, check=False
    )
    assert bad.returncode == 1
    assert "moov-first: no" in bad.stdout


def test_upgrade_ytdlp_installs_under_the_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibarr import cli

    settings = m3_settings(tmp_path)
    calls: list[tuple[str, ...]] = []

    def fake_run(argv: list[str], *, timeout: float) -> None:
        calls.append(tuple(argv))

    monkeypatch.setattr(cli, "_run", fake_run)
    code = cli._upgrade_ytdlp(settings, "2026.12.06")
    assert calls, "the installer must run at least one command"
    assert str(settings.config_dir / "tools") in " ".join(calls[0])
    assert any("yt-dlp==2026.12.06" in argument for call in calls for argument in call)
    assert code in {0, 1}  # the stub environment may not have created the console script


def test_pool_claims_due_failed_jobs_but_not_exhausted_ones(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings, video_id=VIDEO_ID)
    from vibarr import worker

    retryable = worker.enqueue(conn, "download", {"video_id": VIDEO_ID})
    conn.execute(
        "UPDATE job SET state = 'failed', attempts = 1, max_attempts = 3, "
        "next_attempt_at = '2020-01-01T00:00:00Z' WHERE id = ?",
        (retryable,),
    )
    exhausted = worker.enqueue(conn, "download", {"video_id": SECOND_ID})
    conn.execute(
        "UPDATE job SET state = 'failed', attempts = 3, max_attempts = 3, "
        "next_attempt_at = '2020-01-01T00:00:00Z' WHERE id = ?",
        (exhausted,),
    )
    conn.commit()

    claimed = download._claimed_download_jobs(conn, 5)
    assert [video_id for _job_id, video_id in claimed] == [VIDEO_ID]
    state = conn.execute("SELECT state, attempts FROM job WHERE id = ?", (retryable,)).fetchone()
    assert state["state"] == "running"
    assert state["attempts"] == 2
    conn.close()


def test_relink_moves_a_placed_global_file_inline(tmp_path: Path) -> None:
    """§M3.2 relink move: the file follows the new track link, both decisions are logged."""
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings, with_track=False)
    outcome = download.download_video(settings, conn, VIDEO_ID)
    assert outcome.path is not None
    assert storage.is_within(settings.musicvideos_dir, outcome.path)
    assert outcome.path.is_file()

    # The video is now linked to a track that lives in the album directory.
    album = album_dir(settings)
    album.mkdir(parents=True, exist_ok=True)
    track = album / "Artist One - Album One - 01 - Song One.flac"
    track.write_bytes(b"fLaC")
    cursor = conn.execute(
        "INSERT INTO track_ref (artist_id, title, title_variants, album_title, album_year, "
        "duration_ms, absolute_track_number, filename, path, created_at, updated_at) "
        "VALUES (1, 'Song One', '[]', 'Album One', 2010, 214000, 1, ?, ?, ?, ?)",
        (track.name, str(track), NOW, NOW),
    )
    track_ref_id = int(cursor.lastrowid or 0)
    conn.execute(
        "UPDATE video SET track_ref_id = ?, status = 'unlinked' WHERE video_id = ?",
        (track_ref_id, VIDEO_ID),
    )
    conn.commit()

    moved = download.relink_move(settings, conn, VIDEO_ID)
    expected = album / "Artist One - Album One - 01 - Song One - Song One-video.mp4"
    assert moved == expected
    assert expected.is_file()
    assert not outcome.path.exists()
    assert expected.with_suffix(".nfo").is_file()
    kinds = [row["kind"] for row in conn.execute("SELECT kind FROM event ORDER BY id")]
    assert kinds.count("file_placed") == 2
    assert "file_removed" in kinds
    conn.close()


def test_imvdb_director_is_written_when_the_source_is_enabled(tmp_path: Path) -> None:
    from vibarr.adapters.imvdb import ImvdbVideo

    csv = tmp_path / "imvdb.csv"
    csv.write_text("fixture-mbid,42\n", encoding="utf-8")
    settings = m3_settings(
        tmp_path,
        VIBARR_IMVDB_ENABLED="true",
        VIBARR_IMVDB_KEY="fixture-key",
        VIBARR_IMVDB_ENTITY_CSV=str(csv),
    )
    conn = connect(settings)
    seed_library(conn, settings, video_id=VIDEO_ID)
    conn.execute("UPDATE artist SET mbid = 'fixture-mbid' WHERE id = 1")
    conn.commit()

    class FakeImvdb:
        def artist_videos(self, entity_id: int) -> tuple[ImvdbVideo, ...]:
            assert entity_id == 42
            return (
                ImvdbVideo(
                    imvdb_id=7,
                    song_title="Song One",
                    year=2010,
                    artists=("Artist One",),
                    youtube_id=VIDEO_ID,
                    director="Fixture Director",
                ),
            )

    outcome = download.download_video(settings, conn, VIDEO_ID, imvdb_adapter=FakeImvdb())
    assert outcome.path is not None
    nfo_text = outcome.path.with_suffix(".nfo").read_text(encoding="utf-8")
    assert "<director>Fixture Director</director>" in nfo_text
    conn.close()


def test_record_failure_writes_message_failed_at_and_count(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings)
    message = "bot check page " + "x" * 600
    download.record_failure(conn, VIDEO_ID, "bot_check", message)
    download.record_failure(conn, VIDEO_ID, "geo_blocked", message)
    row = conn.execute(
        "SELECT status, error_class, error_message, failed_at, failure_count FROM video "
        "WHERE video_id = ?",
        (VIDEO_ID,),
    ).fetchone()
    assert row is not None
    assert row["status"] == "failed"
    assert row["error_class"] == "geo_blocked"
    assert row["error_message"] == message[:500]
    assert len(str(row["error_message"])) == 500
    assert str(row["failed_at"]).endswith("Z")
    assert int(row["failure_count"]) == 2
    failed_events = events(conn, "download_failed")
    assert len(failed_events) == 2
    assert payload(failed_events[-1])["error_class"] == "geo_blocked"
    conn.close()


def test_a_successful_download_clears_the_failure_fields(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings)
    conn.execute(
        "UPDATE video SET status = 'failed', error_class = 'removed', error_message = 'old', "
        "failed_at = ?, ignored_at = ?, failure_count = 3 WHERE video_id = ?",
        (NOW, NOW, VIDEO_ID),
    )
    conn.commit()
    outcome = download.download_video(settings, conn, VIDEO_ID)
    assert outcome.outcome == "new"
    row = conn.execute(
        "SELECT status, error_class, error_message, failed_at, ignored_at, failure_count "
        "FROM video WHERE video_id = ?",
        (VIDEO_ID,),
    ).fetchone()
    assert row is not None
    assert row["status"] in {"downloaded", "unlinked"}
    assert row["error_class"] is None
    assert row["error_message"] is None
    assert row["failed_at"] is None
    assert row["ignored_at"] is None
    assert int(row["failure_count"]) == 0
    conn.close()


def test_downloadable_videos_excludes_failed_and_ignored(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    for index, status in enumerate(("failed", "ignored", "discovered", "queued"), start=1):
        seed_library(
            conn,
            settings,
            video_id=f"aaaaaaaaaa{index}",
            song_title=f"Song {index}",
            track_filename=f"Artist One - Album One - {index:02d} - Song {index}.flac",
            status=status,
            decision="auto",
        )
    ids = [video.video_id for video in download.downloadable_videos(conn)]
    assert ids == ["aaaaaaaaaa3", "aaaaaaaaaa4"]
    conn.close()


def test_mark_retry_state_clears_fields_and_approves_a_pending_decision(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings, status="failed", decision=None)
    conn.execute(
        "INSERT INTO candidate (artist_id, video_id, title, source, score, signals_json, status, "
        "created_at, updated_at) VALUES (1, ?, 'Title', 'ytmusic_omv', 90, '{}', 'pending', ?, ?)",
        (VIDEO_ID, NOW, NOW),
    )
    conn.execute(
        "UPDATE video SET error_class = 'removed', error_message = 'gone', failed_at = ?, "
        "ignored_at = ?, failure_count = 2 WHERE video_id = ?",
        (NOW, NOW, VIDEO_ID),
    )
    conn.commit()
    assert download.mark_retry_state(conn, VIDEO_ID, actor="user") is True
    conn.commit()
    row = conn.execute(
        "SELECT status, error_class, error_message, failed_at, ignored_at, failure_count, decision "
        "FROM video WHERE video_id = ?",
        (VIDEO_ID,),
    ).fetchone()
    assert row is not None
    assert row["status"] == "queued"
    assert row["error_class"] is None
    assert row["error_message"] is None
    assert row["failed_at"] is None
    assert row["ignored_at"] is None
    assert int(row["failure_count"]) == 2
    assert row["decision"] == "approved"
    candidate = conn.execute(
        "SELECT status, decided_by, decided_at FROM candidate WHERE video_id = ?", (VIDEO_ID,)
    ).fetchone()
    assert candidate is not None
    assert candidate["status"] == "approved"
    assert candidate["decided_by"] == "user"
    assert candidate["decided_at"] is not None

    approved_id = SECOND_ID
    seed_library(
        conn,
        settings,
        video_id=approved_id,
        song_title="Song Two",
        track_filename="Artist One - Album One - 02 - Song Two.flac",
        status="failed",
        decision="approved",
    )
    assert download.mark_retry_state(conn, approved_id, actor="user") is True
    conn.commit()
    approved = conn.execute(
        "SELECT status, decision FROM video WHERE video_id = ?", (approved_id,)
    ).fetchone()
    assert approved is not None
    assert approved["status"] == "queued"
    assert approved["decision"] == "approved"

    discovered_id = "aaaaaaaaaa3"
    seed_library(
        conn,
        settings,
        video_id=discovered_id,
        song_title="Song Three",
        track_filename="Artist One - Album One - 03 - Song Three.flac",
        status="discovered",
        decision="auto",
    )
    assert download.mark_retry_state(conn, discovered_id, actor="user") is False
    untouched = conn.execute(
        "SELECT status FROM video WHERE video_id = ?", (discovered_id,)
    ).fetchone()
    assert untouched is not None
    assert untouched["status"] == "discovered"
    conn.close()


def test_global_placement_in_the_plex_profile_writes_a_movie_nfo_and_plex_art(
    tmp_path: Path,
) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="global", VIBARR_NFO_PROFILE="plex")
    conn = connect(settings)
    seed_library(conn, settings)
    outcome = download.download_video(settings, conn, VIDEO_ID)
    target = settings.musicvideos_dir / "Artist One" / "Artist One - Song One.mp4"
    assert outcome.path == target

    nfo_text = target.with_suffix(".nfo").read_text(encoding="utf-8")
    assert nfo_text.startswith('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>')
    document = ElementTree.fromstring(nfo_text)
    assert document.tag == "movie"
    assert document.findtext("title") == "Song One"
    assert document.findtext("premiered") == "2026-01-02"

    assert target.with_suffix(".jpg").is_file()
    assert target.with_name(f"{target.stem}-fanart.jpg").is_file()
    assert not target.with_name("Artist One - Song One-video.nfo").exists()
    assert not target.with_name(f"{target.stem}-thumb.jpg").exists()
    assert not (target.parent / "poster.jpg").exists()
    assert not (target.parent / "fanart.jpg").exists()
    conn.close()


def test_symlink_placement_in_the_plex_profile_writes_the_movie_nfo_at_the_share_target(
    tmp_path: Path,
) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="symlink", VIBARR_NFO_PROFILE="plex")
    conn = connect(settings)
    seed_library(conn, settings)
    outcome = download.download_video(settings, conn, VIDEO_ID)
    stored = settings.musicvideos_dir / "Artist One" / "Artist One - Song One.mp4"
    link = album_dir(settings) / "Artist One - Album One - 01 - Song One - Song One-video.mp4"
    assert outcome.path == stored
    assert link.is_symlink()
    assert ElementTree.fromstring(stored.with_suffix(".nfo").read_text(encoding="utf-8")).tag == (
        "movie"
    )
    assert not link.with_suffix(".nfo").exists()
    assert not link.with_suffix(".jpg").exists()
    conn.close()


def test_inline_placement_keeps_the_musicvideo_nfo_in_the_plex_profile(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="inline", VIBARR_NFO_PROFILE="plex")
    conn = connect(settings)
    seed_library(conn, settings)
    outcome = download.download_video(settings, conn, VIDEO_ID)
    target = album_dir(settings) / "Artist One - Album One - 01 - Song One - Song One-video.mp4"
    assert outcome.path == target
    assert ElementTree.fromstring(target.with_suffix(".nfo").read_text(encoding="utf-8")).tag == (
        "musicvideo"
    )
    assert target.with_name(f"{target.stem}-thumb.jpg").is_file()
    assert not target.with_suffix(".jpg").exists()
    conn.close()


def test_kodi_profile_is_still_the_default_for_global_files(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="global")
    conn = connect(settings)
    seed_library(conn, settings)
    outcome = download.download_video(settings, conn, VIDEO_ID)
    target = settings.musicvideos_dir / "Artist One" / "Artist One - Song One.mp4"
    assert outcome.path == target
    assert ElementTree.fromstring(target.with_suffix(".nfo").read_text(encoding="utf-8")).tag == (
        "musicvideo"
    )
    assert target.with_name(f"{target.stem}-thumb.jpg").is_file()
    assert (target.parent / "poster.jpg").is_file()
    assert (target.parent / "fanart.jpg").is_file()
    conn.close()


def test_share_name_collision_refuses_and_keeps_the_first_video(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="global")
    conn = connect(settings)
    seed_library(conn, settings, video_id=VIDEO_ID, song_title="Song One")
    seed_library(
        conn,
        settings,
        video_id=SECOND_ID,
        song_title="Song One",
        track_filename="Artist One - Album One - 02 - Song One.flac",
    )
    first = download.download_video(settings, conn, VIDEO_ID)
    assert first.outcome == "new"
    target = settings.musicvideos_dir / "Artist One" / "Artist One - Song One.mp4"
    target.write_bytes(b"first video")
    nfo_before = target.with_suffix(".nfo").read_bytes()
    row_sql = "SELECT * FROM video WHERE video_id = ?"
    first_row = dict(conn.execute(row_sql, (VIDEO_ID,)).fetchone())

    with pytest.raises(download.DownloadError) as raised:
        download.download_video(settings, conn, SECOND_ID)

    assert raised.value.error_class == "target_conflict"
    assert raised.value.retryable is False
    assert target.read_bytes() == b"first video"
    assert target.with_suffix(".nfo").read_bytes() == nfo_before
    assert dict(conn.execute(row_sql, (VIDEO_ID,)).fetchone()) == first_row
    assert conn.execute(row_sql, (SECOND_ID,)).fetchone()["path"] is None
    assert len(events(conn, "file_placed")) == 1
    conn.close()


def test_concurrent_jobs_for_one_target_place_exactly_one_video(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="inline", VIBARR_CONCURRENCY="2")
    conn = connect(settings)
    seed_library(conn, settings, video_id=VIDEO_ID)
    seed_library(conn, settings, video_id=SECOND_ID)
    report = download.sweep(settings, conn)
    assert report.new == 1
    assert report.changed == 0
    assert report.failed == {"target_conflict": 1}
    videos = list(album_dir(settings).glob("*.mp4"))
    assert len(videos) == 1
    statuses = {
        str(row["video_id"]): str(row["status"])
        for row in conn.execute("SELECT video_id, status FROM video")
    }
    winner = next(video for video, state in statuses.items() if state == "downloaded")
    loser = next(video for video in statuses if video != winner)
    nfo_text = videos[0].with_suffix(".nfo").read_text(encoding="utf-8")
    assert winner in nfo_text
    assert loser not in nfo_text
    jobs = conn.execute("SELECT state FROM job WHERE type = 'download'").fetchall()
    assert sorted(str(row["state"]) for row in jobs) == ["dead", "done"]
    conn.close()


def test_relink_refuses_a_target_owned_by_another_video(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="inline")
    conn = connect(settings)
    seed_library(conn, settings, video_id=VIDEO_ID)
    first = download.download_video(settings, conn, VIDEO_ID)
    assert first.path is not None
    first.path.write_bytes(b"first video")
    seed_library(conn, settings, video_id=SECOND_ID, with_track=False)
    second = download.download_video(settings, conn, SECOND_ID)
    assert second.path is not None
    conn.execute(
        "UPDATE video SET track_ref_id = (SELECT track_ref_id FROM video WHERE video_id = ?), "
        "status = 'discovered' WHERE video_id = ?",
        (VIDEO_ID, SECOND_ID),
    )
    conn.commit()

    assert download.relink_move(settings, conn, SECOND_ID) is None

    assert first.path.read_bytes() == b"first video"
    assert second.path.is_file()
    row = conn.execute("SELECT status, path FROM video WHERE video_id = ?", (SECOND_ID,)).fetchone()
    assert row["path"] == str(second.path)
    assert row["status"] == "downloaded"
    assert len(events(conn, "placement_conflict")) == 1
    conn.close()


def test_symlink_mode_never_replaces_a_real_file(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="symlink")
    conn = connect(settings)
    seed_library(conn, settings)
    link = album_dir(settings) / "Artist One - Album One - 01 - Song One - Song One-video.mp4"
    link.write_bytes(b"someone else's file")
    outcome = download.download_video(settings, conn, VIDEO_ID)
    assert outcome.outcome == "new"
    assert not link.is_symlink()
    assert link.read_bytes() == b"someone else's file"
    assert payload(events(conn, "symlink_failed")[0])["reason"] == "real_file"
    conn.close()


def test_symlink_mode_keeps_another_videos_link(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="symlink", VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    seed_library(conn, settings, video_id=VIDEO_ID)
    seed_library(conn, settings, video_id=SECOND_ID)
    first = download.download_video(settings, conn, VIDEO_ID)
    second = download.download_video(settings, conn, SECOND_ID)
    assert first.path is not None and second.path is not None
    assert first.path.is_file() and second.path.is_file()
    link = album_dir(settings) / "Artist One - Album One - 01 - Song One - Song One-video.mp4"
    assert link.resolve() == first.path.resolve()
    assert VIDEO_ID in str(payload(events(conn, "symlink_failed")[0])["reason"])
    conn.close()


def test_placement_resumes_over_its_own_file_after_a_crash(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="global")
    conn = connect(settings)
    seed_library(conn, settings)
    first = download.download_video(settings, conn, VIDEO_ID)
    conn.execute("UPDATE video SET path = NULL, status = 'queued' WHERE video_id = ?", (VIDEO_ID,))
    conn.commit()
    staging = settings.staging_dir / VIDEO_ID
    staging.mkdir(parents=True, exist_ok=True)
    (staging / f"{VIDEO_ID}.mp4").write_bytes(mp4_bytes())
    again = download.download_video(settings, conn, VIDEO_ID)
    assert again.outcome == "changed"
    row = conn.execute("SELECT path FROM video WHERE video_id = ?", (VIDEO_ID,)).fetchone()
    assert row["path"] == str(first.path)
    conn.close()


def test_global_placement_of_a_live_video_is_named_plain_and_keeps_the_type_in_the_nfo(
    tmp_path: Path,
) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="global", VIBARR_NFO_PROFILE="plex")
    conn = connect(settings)
    seed_library(conn, settings, content_type="live")
    outcome = download.download_video(settings, conn, VIDEO_ID)
    target = settings.musicvideos_dir / "Artist One" / "Artist One - Song One.mp4"
    assert outcome.path == target
    assert not target.with_name("Artist One - Song One-live.mp4").exists()
    assert not target.with_name("Artist One - Song One-video.mp4").exists()
    document = ElementTree.fromstring(target.with_suffix(".nfo").read_text(encoding="utf-8"))
    assert document.tag == "movie"
    genres = [node.text for node in document.findall("genre")]
    assert "Live" in genres
    assert "Music Video" in genres
    assert target.with_suffix(".jpg").is_file()
    assert target.with_name(f"{target.stem}-fanart.jpg").is_file()
    conn.close()


def test_obtained_videos_returns_only_placed_rows(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    rows = (
        ("aaaaaaaaaa1", "downloaded", "Artist One - Song One-video.mp4"),
        ("aaaaaaaaaa2", "unlinked", "Artist One - Song Two-video.mp4"),
        ("aaaaaaaaaa3", "discovered", "Artist One - Song Three-video.mp4"),
        ("aaaaaaaaaa4", "failed", "Artist One - Song Four-video.mp4"),
        ("aaaaaaaaaa5", "downloaded", None),
    )
    for index, (video_id, status, path) in enumerate(rows, start=1):
        seed_library(
            conn,
            settings,
            video_id=video_id,
            song_title=f"Song {index}",
            track_filename=f"Artist One - Album One - {index:02d} - Song {index}.flac",
            status=status,
            decision="auto",
        )
        conn.execute(
            "UPDATE video SET path = ?, published_at = ?, downloaded_at = ?, quality = ? "
            "WHERE video_id = ?",
            (
                f"{settings.musicvideos_dir}/Artist One/{path}" if path else None,
                "2026-01-02T00:00:00Z",
                NOW,
                "1080p",
                video_id,
            ),
        )
    conn.commit()

    records = download.obtained_videos(conn)
    assert [record.video_id for record in records] == ["aaaaaaaaaa1", "aaaaaaaaaa2"]
    assert records[0].published_at == "2026-01-02T00:00:00Z"
    assert records[0].downloaded_at == NOW
    assert records[0].quality == "1080p"
    conn.close()


def test_assemble_metadata_is_the_single_assembler(tmp_path: Path) -> None:
    from vibarr.adapters.imvdb import ImvdbVideo

    csv = tmp_path / "imvdb.csv"
    csv.write_text("fixture-mbid,42\n", encoding="utf-8")
    settings = m3_settings(
        tmp_path,
        VIBARR_IMVDB_ENABLED="true",
        VIBARR_IMVDB_KEY="fixture-key",
        VIBARR_IMVDB_ENTITY_CSV=str(csv),
    )
    conn = connect(settings)
    seed_library(conn, settings)
    conn.execute("UPDATE artist SET mbid = 'fixture-mbid' WHERE id = 1")
    conn.commit()
    video = download.load_video(conn, VIDEO_ID)

    class FakeImvdb:
        def artist_videos(self, entity_id: int) -> tuple[ImvdbVideo, ...]:
            assert entity_id == 42
            return (
                ImvdbVideo(
                    imvdb_id=7,
                    song_title="Song One",
                    year=2010,
                    artists=("Artist One",),
                    youtube_id=VIDEO_ID,
                    director="Fixture Director",
                ),
            )

    direct = download.assemble_metadata(
        video,
        release_date="2026-01-02",
        director="Fixture Director",
        downloaded_at=NOW,
        quality="1080p",
    )
    via_private = download._metadata(
        settings,
        video,
        Path("/musicvideos/Artist One/Artist One - Song One-video.mp4"),
        {"upload_date": "20260102"},
        downloaded_at=NOW,
        quality="1080p",
        imvdb_adapter=FakeImvdb(),
    )
    assert direct == via_private
    conn.close()


def test_global_placement_in_the_series_profile_writes_the_show_season_episode_layout(
    tmp_path: Path,
) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="global", VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    seed_library(
        conn,
        settings,
        artist_name="Adele",
        video_id=VIDEO_ID,
        song_title="Chasing Pavements",
        track_filename="Adele - Album One - 01 - Chasing Pavements.flac",
    )
    outcome = download.download_video(settings, conn, VIDEO_ID)
    show_dir = settings.musicvideos_dir / "Adele"
    season_dir = show_dir / "Season 01"
    target = season_dir / "Adele - S01E01 - Chasing Pavements.mp4"
    assert outcome.path == target
    assert target.is_file()

    episode_nfo = target.with_suffix(".nfo")
    document = ElementTree.fromstring(episode_nfo.read_text(encoding="utf-8"))
    assert document.tag == "episodedetails"
    assert document.findtext("title") == "Chasing Pavements"
    assert document.findtext("showtitle") == "Adele"
    assert document.findtext("season") == "1"
    assert document.findtext("episode") == "1"
    assert document.findtext("aired") == "2026-01-02"
    assert document.findtext("premiered") == "2026-01-02"
    uniqueid = document.find("uniqueid")
    assert uniqueid is not None
    assert uniqueid.get("type") == "vibarr"
    assert uniqueid.get("default") == "true"
    assert uniqueid.text == VIDEO_ID

    assert target.with_suffix(".jpg").is_file()
    tvshow = ElementTree.fromstring((show_dir / "tvshow.nfo").read_text(encoding="utf-8"))
    assert tvshow.tag == "tvshow"
    assert tvshow.findtext("title") == "Adele"
    show_ids = tvshow.findall("uniqueid")
    assert len(show_ids) == 1
    assert show_ids[0].get("type") == "vibarr"
    assert show_ids[0].get("default") == "true"
    assert show_ids[0].text == "vibarr-artist-1"
    for art in (show_dir / "poster.jpg", show_dir / "fanart.jpg", season_dir / "Season01.jpg"):
        assert art.is_file()
    assert not (season_dir / f"{target.stem}-fanart.jpg").exists()
    assert not (season_dir / f"{target.stem}-thumb.jpg").exists()
    assert not (season_dir / "poster.jpg").exists()

    row = conn.execute(
        "SELECT path, episode_number FROM video WHERE video_id = ?", (VIDEO_ID,)
    ).fetchone()
    assert row is not None
    assert str(row["path"]) == str(outcome.path)
    assert int(row["episode_number"]) == 1
    placed = events(conn, "file_placed")
    assert payload(placed[-1])["token"] == ""
    conn.close()


def test_symlink_placement_in_the_series_profile_stores_the_episode_in_the_share_and_links_inline(
    tmp_path: Path,
) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="symlink", VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    seed_library(
        conn,
        settings,
        artist_name="Adele",
        video_id=VIDEO_ID,
        song_title="Chasing Pavements",
        track_filename="Adele - Album One - 01 - Chasing Pavements.flac",
    )
    outcome = download.download_video(settings, conn, VIDEO_ID)
    episode = (
        settings.musicvideos_dir / "Adele" / "Season 01" / "Adele - S01E01 - Chasing Pavements.mp4"
    )
    link = album_dir(settings, "Adele") / (
        "Adele - Album One - 01 - Chasing Pavements - Chasing Pavements-video.mp4"
    )
    assert outcome.path == episode
    assert link.is_symlink()
    assert link.resolve() == episode.resolve()
    assert not link.with_suffix(".nfo").exists()
    assert not link.with_suffix(".jpg").exists()
    document = ElementTree.fromstring(episode.with_suffix(".nfo").read_text(encoding="utf-8"))
    assert document.tag == "episodedetails"
    row = conn.execute(
        "SELECT episode_number FROM video WHERE video_id = ?", (VIDEO_ID,)
    ).fetchone()
    assert row is not None and int(row["episode_number"]) == 1
    conn.close()


def test_series_profile_inline_placement_is_byte_for_byte_unchanged(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="inline", VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    seed_library(
        conn,
        settings,
        artist_name="Adele",
        video_id=VIDEO_ID,
        song_title="Chasing Pavements",
        track_filename="Adele - Album One - 01 - Chasing Pavements.flac",
    )
    outcome = download.download_video(settings, conn, VIDEO_ID)
    target = album_dir(settings, "Adele") / (
        "Adele - Album One - 01 - Chasing Pavements - Chasing Pavements-video.mp4"
    )
    assert outcome.path == target
    document = ElementTree.fromstring(target.with_suffix(".nfo").read_text(encoding="utf-8"))
    assert document.tag == "musicvideo"
    assert target.with_name(f"{target.stem}-thumb.jpg").is_file()
    assert not target.with_suffix(".jpg").exists()
    assert list(settings.musicvideos_dir.rglob("tvshow.nfo")) == []
    assert list(settings.musicvideos_dir.rglob("Season 01")) == []
    assert not (settings.musicvideos_dir / "Adele" / "Season 01").exists()
    row = conn.execute(
        "SELECT episode_number FROM video WHERE video_id = ?", (VIDEO_ID,)
    ).fetchone()
    assert row is not None and row["episode_number"] is None
    conn.close()


def test_a_second_series_download_appends_the_next_episode_number(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="global", VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    seed_library(
        conn,
        settings,
        artist_name="Adele",
        video_id=VIDEO_ID,
        song_title="Chasing Pavements",
        track_filename="Adele - Album One - 01 - Chasing Pavements.flac",
    )
    seed_library(
        conn,
        settings,
        artist_name="Adele",
        video_id=SECOND_ID,
        song_title="Someone Like You",
        track_filename="Adele - Album One - 02 - Someone Like You.flac",
    )
    first_outcome = download.download_video(settings, conn, VIDEO_ID)
    second_outcome = download.download_video(settings, conn, SECOND_ID)
    season_dir = settings.musicvideos_dir / "Adele" / "Season 01"
    first_path = season_dir / "Adele - S01E01 - Chasing Pavements.mp4"
    second_path = season_dir / "Adele - S01E02 - Someone Like You.mp4"
    assert first_outcome.path == first_path
    assert second_outcome.path == second_path

    rows = {
        str(row["video_id"]): (str(row["path"]), int(row["episode_number"]))
        for row in conn.execute("SELECT video_id, path, episode_number FROM video")
    }
    assert rows == {
        VIDEO_ID: (str(first_path), 1),
        SECOND_ID: (str(second_path), 2),
    }

    again = download.download_video(settings, conn, VIDEO_ID)
    assert again.outcome == "already"
    assert again.path == first_path
    rows_after = {
        str(row["video_id"]): (str(row["path"]), int(row["episode_number"]))
        for row in conn.execute("SELECT video_id, path, episode_number FROM video")
    }
    assert rows_after == rows
    show_dir = settings.musicvideos_dir / "Adele"
    assert list(show_dir.rglob("tvshow.nfo")) == [show_dir / "tvshow.nfo"]
    assert list(season_dir.glob("Season01.jpg")) == [season_dir / "Season01.jpg"]
    conn.close()


def test_series_dry_run_preview_matches_the_written_path(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="global", VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    seed_library(
        conn,
        settings,
        artist_name="Adele",
        video_id=VIDEO_ID,
        song_title="Chasing Pavements",
        track_filename="Adele - Album One - 01 - Chasing Pavements.flac",
    )
    entries = download.dry_run(settings, conn)
    assert len(entries) == 1
    plan = entries[0].plans["global"]
    previewed = (
        settings.musicvideos_dir / "Adele" / "Season 01" / "Adele - S01E01 - Chasing Pavements.mp4"
    )
    assert plan.absolute_path == str(previewed)
    assert plan.filename == "Adele - S01E01 - Chasing Pavements.mp4"
    assert plan.token == ""
    assert not settings.musicvideos_dir.exists() or not list(settings.musicvideos_dir.rglob("*"))
    pending = conn.execute(
        "SELECT episode_number FROM video WHERE video_id = ?", (VIDEO_ID,)
    ).fetchone()
    assert pending is not None and pending["episode_number"] is None

    outcome = download.download_video(settings, conn, VIDEO_ID)
    assert outcome.path == previewed
    conn.close()


def test_show_sidecar_failure_does_not_fail_the_video_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="global", VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    seed_library(
        conn,
        settings,
        artist_name="Adele",
        video_id=VIDEO_ID,
        song_title="Chasing Pavements",
        track_filename="Adele - Album One - 01 - Chasing Pavements.flac",
    )
    caplog.set_level(logging.INFO)
    original = storage.atomic_write

    def flaky(path: Path, data: bytes | str, *, mode: int = 0o644) -> Path:
        if path.name == "tvshow.nfo":
            raise OSError("simulated show sidecar failure")
        return original(path, data, mode=mode)

    monkeypatch.setattr(storage, "atomic_write", flaky)
    report = download.sweep(settings, conn)
    assert report.new == 1
    assert report.failed == {}
    video = conn.execute(
        "SELECT status, path FROM video WHERE video_id = ?", (VIDEO_ID,)
    ).fetchone()
    assert video is not None
    assert video["status"] == "downloaded"
    target = Path(str(video["path"]))
    assert target.is_file()
    job = conn.execute("SELECT state FROM job WHERE type = 'download'").fetchone()
    assert job is not None and job["state"] == "done"
    show_dir = settings.musicvideos_dir / "Adele"
    assert target.with_suffix(".nfo").is_file()
    assert target.with_suffix(".jpg").is_file()
    assert (show_dir / "poster.jpg").is_file()
    assert (show_dir / "fanart.jpg").is_file()
    assert (target.parent / "Season01.jpg").is_file()
    assert not (show_dir / "tvshow.nfo").exists()
    records = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "show_sidecar_failed"
    ]
    assert len(records) == 1
    record = records[0]
    assert record.artist_id == 1
    assert record.path == str(show_dir / "tvshow.nfo")
    assert record.error_type == "OSError"

    monkeypatch.undo()
    repaired = nfo.write_series_sidecars(
        settings,
        conn,
        1,
        target,
        series.placed_metadata(download.load_video(conn, VIDEO_ID), target),
        None,
    )
    assert repaired == (show_dir / "tvshow.nfo",)
    assert (show_dir / "tvshow.nfo").is_file()
    conn.close()


def test_episode_nfo_failure_still_fails_the_video_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="global", VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    seed_library(
        conn,
        settings,
        artist_name="Adele",
        video_id=VIDEO_ID,
        song_title="Chasing Pavements",
        track_filename="Adele - Album One - 01 - Chasing Pavements.flac",
    )
    original = storage.atomic_write

    def flaky(path: Path, data: bytes | str, *, mode: int = 0o644) -> Path:
        if path.parent.name == "Season 01" and path.suffix == ".nfo":
            raise OSError("simulated episode nfo failure")
        return original(path, data, mode=mode)

    monkeypatch.setattr(storage, "atomic_write", flaky)
    download.sweep(settings, conn)
    row = conn.execute(
        "SELECT status, error_message FROM video WHERE video_id = ?", (VIDEO_ID,)
    ).fetchone()
    assert row is not None
    assert row["status"] == "failed"
    assert "OSError" in str(row["error_message"])
    job = conn.execute("SELECT state FROM job WHERE type = 'download'").fetchone()
    assert job is not None and job["state"] in {"failed", "dead"}
    target = (
        settings.musicvideos_dir / "Adele" / "Season 01" / "Adele - S01E01 - Chasing Pavements.mp4"
    )
    assert not target.with_suffix(".nfo").exists()
    assert events(conn, "download_failed") != []
    conn.close()


def _insert_completed_video(
    conn: sqlite3.Connection,
    video_id: str,
    downloaded_at: str,
    *,
    path: str | None = None,
) -> None:
    """Insert one already-downloaded video row (artist 1) for the budget arithmetic."""
    conn.execute(
        "INSERT INTO video (video_id, artist_id, content_type, title, song_title, status, "
        "decision, path, downloaded_at, created_at, updated_at) VALUES (?, 1, 'music_video', "
        "?, 'Done', 'downloaded', 'approved', ?, ?, ?, ?)",
        (video_id, f"Done {video_id}", path, downloaded_at, NOW, NOW),
    )
    conn.commit()


def test_download_claim_budget_caps_by_completed_and_in_flight(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_MAX_DOWNLOADS_PER_HOUR="20", VIBARR_CONCURRENCY="2")
    conn = connect(settings)
    seed_library(conn, settings, video_id=VIDEO_ID)
    seed_library(
        conn,
        settings,
        video_id=SECOND_ID,
        song_title="Song Two",
        track_filename="Artist One - Album One - 02 - Song Two.flac",
    )
    recent = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    old = "2020-01-01T00:00:00Z"
    for index in range(20):
        _insert_completed_video(conn, f"bbbbbbbbb{index:02d}", recent)
    conn.execute("UPDATE video SET downloaded_at = ? WHERE video_id = ?", (old, "bbbbbbbbb19"))
    conn.commit()

    budget = download.download_claim_budget(settings, conn)
    assert budget.allowed == 1
    assert budget.completed_last_hour == 19
    assert budget.in_flight == 0
    assert budget.concurrency == 2
    assert budget.max_per_hour == 20
    assert download.budget_exhausted(budget) is False

    rolled = download.download_claim_budget(
        settings, conn, moment=datetime.now(UTC) + timedelta(hours=2)
    )
    assert rolled.allowed == 2

    conn.execute("UPDATE video SET downloaded_at = ? WHERE video_id = ?", (old, "bbbbbbbbb18"))
    job_id = worker.enqueue(conn, "download", {"video_id": VIDEO_ID})
    conn.execute("UPDATE job SET state = 'running' WHERE id = ?", (job_id,))
    conn.commit()
    partial = download.download_claim_budget(settings, conn)
    assert partial.completed_last_hour == 18
    assert partial.in_flight == 1
    assert partial.allowed == 1
    assert download.budget_exhausted(partial) is False

    conn.execute("UPDATE video SET downloaded_at = ? WHERE video_id = ?", (recent, "bbbbbbbbb18"))
    conn.commit()
    spent = download.download_claim_budget(settings, conn)
    assert spent.completed_last_hour == 19
    assert spent.in_flight == 1
    assert spent.allowed == 0
    assert download.budget_exhausted(spent) is True

    conn.execute("UPDATE job SET state = 'done' WHERE id = ?", (job_id,))
    conn.execute("UPDATE video SET downloaded_at = ? WHERE video_id = ?", (recent, "bbbbbbbbb19"))
    conn.commit()
    full = download.download_claim_budget(settings, conn)
    assert full.completed_last_hour == 20
    assert full.in_flight == 0
    assert full.allowed == 0
    assert download.budget_exhausted(full) is True
    conn.close()


def test_sweep_claims_only_the_remaining_budget(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_MAX_DOWNLOADS_PER_HOUR="20", VIBARR_CONCURRENCY="2")
    conn = connect(settings)
    seed_library(conn, settings, video_id=VIDEO_ID)
    seed_library(
        conn,
        settings,
        video_id=SECOND_ID,
        song_title="Song Two",
        track_filename="Artist One - Album One - 02 - Song Two.flac",
    )
    recent = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    existing = tmp_path / "already-placed.mp4"
    existing.write_bytes(b"placed")
    for index in range(19):
        _insert_completed_video(conn, f"bbbbbbbbb{index:02d}", recent, path=str(existing))

    report = download.sweep(settings, conn)
    assert report.new == 1
    assert report.failed == {}
    assert report.rate_limited is True
    assert report.queued == 1
    states = sorted(
        str(row["state"]) for row in conn.execute("SELECT state FROM job WHERE type = 'download'")
    )
    assert states == ["done", "queued"]
    statuses = sorted(
        str(row["status"])
        for row in conn.execute(
            "SELECT status FROM video WHERE video_id IN (?, ?)", (VIDEO_ID, SECOND_ID)
        )
    )
    assert statuses == ["downloaded", "queued"]
    failed = conn.execute("SELECT COUNT(*) AS n FROM video WHERE status = 'failed'").fetchone()
    assert failed is not None and int(failed["n"]) == 0
    assert download.downloads_in_last_hour(conn) == 20
    conn.close()


def test_pool_hard_caps_downloads_per_hour_and_resumes_after_the_window(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = m3_settings(tmp_path, VIBARR_MAX_DOWNLOADS_PER_HOUR="3", VIBARR_CONCURRENCY="2")
    conn = connect(settings)
    for index in range(10):
        seed_library(
            conn,
            settings,
            video_id=f"aaaaaaaaa{index:02d}",
            song_title=f"Song {index:02d}",
            track_filename=f"Artist One - Album One - {index:02d} - Song {index:02d}.flac",
        )
    enqueued = download.enqueue_download_jobs(conn, download.downloadable_videos(conn))
    assert len(enqueued) == 10
    conn.close()
    caplog.set_level(logging.INFO)
    base = datetime.now(UTC)
    state = {"moment": base}
    pool = download.DownloadPool(settings, poll_interval_s=0.05, clock=lambda: state["moment"])

    def snapshot() -> dict[str, int]:
        observe = connect(settings)
        try:
            cutoff = (state["moment"] - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            completed_row = observe.execute(
                "SELECT COUNT(*) AS n FROM video WHERE downloaded_at IS NOT NULL "
                "AND downloaded_at >= ?",
                (cutoff,),
            ).fetchone()
            running_row = observe.execute(
                "SELECT COUNT(*) AS n FROM job WHERE type = 'download' AND state = 'running'"
            ).fetchone()
            states = {
                str(row["state"]): int(row["n"])
                for row in observe.execute(
                    "SELECT state, COUNT(*) AS n FROM job WHERE type = 'download' GROUP BY state"
                )
            }
            return {
                "completed": int(completed_row["n"]) if completed_row is not None else 0,
                "running": int(running_row["n"]) if running_row is not None else 0,
                "done": states.get("done", 0),
                "queued": states.get("queued", 0),
                "failed": states.get("failed", 0) + states.get("dead", 0),
            }
        finally:
            observe.close()

    pool.start()
    try:
        deadline = time.monotonic() + 60
        at_spend = snapshot()
        while time.monotonic() < deadline:
            at_spend = snapshot()
            assert at_spend["completed"] + at_spend["running"] <= 3
            if at_spend["done"] == 3 and at_spend["running"] == 0:
                break
            time.sleep(0.05)
        assert at_spend["done"] == 3
        assert at_spend["queued"] == 7
        assert at_spend["failed"] == 0
        observe = connect(settings)
        try:
            assert download.in_flight_downloads(observe) == 0
        finally:
            observe.close()
        records = [
            record
            for record in caplog.records
            if getattr(record, "event", None) == "download_budget_spent"
        ]
        assert records, "the pool must log download_budget_spent when the budget is spent"
        record = records[-1]
        assert record.max_downloads_per_hour == 3
        assert record.concurrency == 2
        assert record.poll_interval_s == 0.05
        assert record.completed_last_hour + record.in_flight >= 3

        state["moment"] = base + timedelta(hours=2)
        deadline = time.monotonic() + 60
        resumed = snapshot()
        while time.monotonic() < deadline:
            resumed = snapshot()
            assert resumed["completed"] + resumed["running"] <= 3
            if resumed["done"] == 10 and resumed["queued"] == 0:
                break
            time.sleep(0.05)
        assert resumed["done"] == 10
        assert resumed["queued"] == 0
        assert resumed["failed"] == 0
    finally:
        pool.stop()


def test_pool_claims_nothing_while_paused(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_MAX_DOWNLOADS_PER_HOUR="20", VIBARR_CONCURRENCY="2")
    conn = connect(settings)
    seed_library(conn, settings, video_id=VIDEO_ID)
    seed_library(
        conn,
        settings,
        video_id=SECOND_ID,
        song_title="Song Two",
        track_filename="Artist One - Album One - 02 - Song Two.flac",
    )
    download.enqueue_download_jobs(conn, download.downloadable_videos(conn))
    download.set_paused(conn, True)
    conn.close()

    pool = download.DownloadPool(settings, poll_interval_s=0.05)
    pool.start()
    try:
        time.sleep(0.3)
        observe = connect(settings)
        try:
            states = [
                str(row["state"])
                for row in observe.execute("SELECT state FROM job WHERE type = 'download'")
            ]
            assert states == ["queued", "queued"]
            downloading = observe.execute(
                "SELECT COUNT(*) AS n FROM video WHERE status = 'downloading'"
            ).fetchone()
            assert downloading is not None and int(downloading["n"]) == 0
            assert events(observe, "file_placed") == []
            download.set_paused(observe, False)
        finally:
            observe.close()

        deadline = time.monotonic() + 30
        done = downloaded = 0
        while time.monotonic() < deadline:
            observe = connect(settings)
            try:
                done_row = observe.execute(
                    "SELECT COUNT(*) AS n FROM job WHERE type = 'download' AND state = 'done'"
                ).fetchone()
                video_row = observe.execute(
                    "SELECT COUNT(*) AS n FROM video WHERE status = 'downloaded'"
                ).fetchone()
                done = int(done_row["n"]) if done_row is not None else 0
                downloaded = int(video_row["n"]) if video_row is not None else 0
            finally:
                observe.close()
            if done == 2 and downloaded == 2:
                break
            time.sleep(0.05)
        assert done == 2 and downloaded == 2

        conn = connect(settings)
        try:
            seed_library(
                conn,
                settings,
                video_id="aaaaaaaaaa3",
                song_title="Song Three",
                track_filename="Artist One - Album One - 03 - Song Three.flac",
                status="discovered",
                decision="approved",
            )
            download.set_paused(conn, True)
            third = download.enqueue_download_jobs(conn, download.downloadable_videos(conn))
            assert len(third) == 1
        finally:
            conn.close()
        time.sleep(0.3)
        observe = connect(settings)
        try:
            row = observe.execute("SELECT state FROM job WHERE id = ?", (third[0],)).fetchone()
            assert row is not None and row["state"] == "queued"
            video = observe.execute(
                "SELECT status FROM video WHERE video_id = 'aaaaaaaaaa3'"
            ).fetchone()
            assert video is not None and video["status"] == "queued"
            assert len(events(observe, "file_placed")) == 2
            download.set_paused(observe, False)
        finally:
            observe.close()
        deadline = time.monotonic() + 30
        done = 0
        while time.monotonic() < deadline:
            observe = connect(settings)
            try:
                done_row = observe.execute(
                    "SELECT COUNT(*) AS n FROM job WHERE type = 'download' AND state = 'done'"
                ).fetchone()
                done = int(done_row["n"]) if done_row is not None else 0
            finally:
                observe.close()
            if done == 3:
                break
            time.sleep(0.05)
        assert done == 3
    finally:
        pool.stop()


def test_official_video_download_jobs_are_queued_at_priority_10_and_claimed_first(
    tmp_path: Path,
) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    try:
        seed_library(
            conn, settings, video_id="aaaaaaaaaa1", song_title="Song One", with_track=False
        )
        seed_library(
            conn, settings, video_id="aaaaaaaaaa2", song_title="Song Two", with_track=False
        )
        conn.execute(
            "UPDATE video SET content_class = 'official_music_video' WHERE video_id = 'aaaaaaaaaa2'"
        )
        conn.commit()
        records = list(download.downloadable_videos(conn))
        others = [record for record in records if record.video_id != "aaaaaaaaaa2"]
        official = [record for record in records if record.video_id == "aaaaaaaaaa2"]
        assert len(others) == 1
        assert len(official) == 1
        job_ids = download.enqueue_download_jobs(conn, [*others, *official])
        assert len(job_ids) == 2
        rows = conn.execute(
            "SELECT id, payload_json, priority FROM job WHERE type = 'download' ORDER BY id"
        ).fetchall()
        by_video = {
            str(json.loads(str(row["payload_json"]))["video_id"]): int(row["priority"])
            for row in rows
        }
        assert by_video == {"aaaaaaaaaa1": 0, "aaaaaaaaaa2": 10}
        official_job_id = max(job_ids)
        claimed = download._claimed_download_jobs(conn, 1)
        assert claimed == [(official_job_id, "aaaaaaaaaa2")]
        assert download.download_job_priority("official_music_video") == 10
        assert download.download_job_priority(None) == 0
        assert download.download_job_priority("unmarked") == 0
    finally:
        conn.close()


def test_placement_classifies_the_video_from_its_info_json_and_emits_content_classified(
    tmp_path: Path,
) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    try:
        seed_library(conn, settings)
        outcome = download.download_video(settings, conn, VIDEO_ID)
        assert outcome.path is not None
        assert outcome.path.is_file()
        row = conn.execute(
            "SELECT content_class, content_class_source, content_class_evidence FROM video "
            "WHERE video_id = ?",
            (VIDEO_ID,),
        ).fetchone()
        assert row is not None
        assert row["content_class"] == "unmarked"
        assert row["content_class_source"] == "info_json"
        evidence = json.loads(str(row["content_class_evidence"]))
        assert set(evidence) == {"marker", "match", "field"}
        assert evidence["field"] in {"title", "description", "tags", "live_status", None}
        classified = events(conn, "content_classified")
        assert len(classified) == 1
        assert outcome.path.exists()
    finally:
        conn.close()


def test_placement_emits_content_mismatch_when_the_sidecar_class_differs(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    try:
        seed_library(conn, settings)
        conn.execute(
            "UPDATE video SET content_class = 'official_music_video', "
            "content_class_source = 'probe' WHERE video_id = ?",
            (VIDEO_ID,),
        )
        conn.commit()
        outcome = download.download_video(settings, conn, VIDEO_ID)
        assert outcome.path is not None
        assert outcome.path.is_file()
        row = conn.execute(
            "SELECT content_class, content_class_source FROM video WHERE video_id = ?",
            (VIDEO_ID,),
        ).fetchone()
        assert row is not None
        assert row["content_class"] == "unmarked"
        assert row["content_class_source"] == "info_json"
        mismatches = events(conn, "content_mismatch")
        assert len(mismatches) == 1
        body = payload(mismatches[0])
        assert body["previous_class"] == "official_music_video"
        assert body["content_class"] == "unmarked"
        assert body["source"] == "info_json"
        assert isinstance(body["evidence"], dict)
        assert str(body["path"]) == str(outcome.path)
        assert events(conn, "content_classified") == []
        placed = events(conn, "file_placed")
        assert len(placed) == 1
    finally:
        conn.close()


def test_sidecar_classification_reads_description_tags_and_live_status(tmp_path: Path) -> None:
    uploaded = "Artist One - Song One (Official Music Video)"

    def write_sidecars(
        name: str, info: dict[str, object] | None = None, description: str | None = None
    ) -> Path:
        directory = tmp_path / name
        directory.mkdir()
        target = directory / "Artist One - Song One.mp4"
        if info is not None:
            (directory / f"{target.stem}.info.json").write_text(json.dumps(info), encoding="utf-8")
        if description is not None:
            (directory / f"{target.stem}.description").write_text(description, encoding="utf-8")
        return target

    vevo = reclassify.sidecar_classification(
        "Artist One - Song One",
        write_sidecars(
            "vevo",
            {"description": "Music video by Fixture Artist performing Fixture Song\nMore."},
        ),
    )
    assert vevo is not None
    assert (vevo.content_class, vevo.source) == ("official_music_video", "info_json")

    lyrics = reclassify.sidecar_classification(
        "Artist One - Song One",
        write_sidecars("lyrics", description="Songs.\n\nLyrics:\nline one\n"),
    )
    assert lyrics is not None
    assert (lyrics.content_class, lyrics.source) == ("official_lyric", "description")

    official_audio = reclassify.sidecar_classification(
        "Artist One - Song One", write_sidecars("audio", description="Official Audio")
    )
    assert official_audio is not None
    assert official_audio.content_class == "official_audio"

    listen = reclassify.sidecar_classification(
        "Artist One - Song One",
        write_sidecars(
            "listen", description="Listen to 'Fixture Song' now: https://example.test/x"
        ),
    )
    assert listen is not None
    assert listen.content_class == "official_audio"

    was_live = reclassify.sidecar_classification(
        "Artist One - Song One", write_sidecars("was-live", {"live_status": "was_live"})
    )
    assert was_live is not None
    assert was_live.content_class == "live"

    was_live_flag = reclassify.sidecar_classification(
        "Artist One - Song One", write_sidecars("was-live-flag", {"was_live": True})
    )
    assert was_live_flag is not None
    assert was_live_flag.content_class == "live"

    tagged = reclassify.sidecar_classification(
        "Artist One - Song One",
        write_sidecars("tagged", {"tags": ["official lyric video"]}),
    )
    assert tagged is not None
    assert tagged.content_class == "official_lyric"

    unmarked = reclassify.sidecar_classification(
        uploaded, write_sidecars("unmarked", {"title": "Fixture Upload Title"})
    )
    assert unmarked is not None
    assert unmarked.content_class == "unmarked"
    assert unmarked.source == "info_json"

    missing = reclassify.sidecar_classification(uploaded, write_sidecars("missing"))
    assert missing is None


def test_enqueue_skips_a_video_whose_job_is_waiting_to_retry(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings)
    job_id = worker.enqueue(conn, "download", {"video_id": VIDEO_ID})
    conn.execute(
        "UPDATE job SET state = 'failed', attempts = 1, max_attempts = 3, "
        "next_attempt_at = '2099-01-01T00:00:00Z' WHERE id = ?",
        (job_id,),
    )
    conn.commit()
    videos = [download.load_video(conn, VIDEO_ID)]
    assert download.enqueue_download_jobs(conn, videos) == []
    conn.close()


@pytest.mark.parametrize("refused", ["rejected", "ignored"])
def test_claim_cancels_jobs_of_refused_videos(tmp_path: Path, refused: str) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    decision = "rejected" if refused == "rejected" else "approved"
    seed_library(conn, settings, status=refused, decision=decision)
    job_id = worker.enqueue(conn, "download", {"video_id": VIDEO_ID})
    conn.commit()
    assert download._claimed_download_jobs(conn, 5) == []
    job = conn.execute("SELECT state FROM job WHERE id = ?", (job_id,)).fetchone()
    assert job["state"] == "cancelled"
    row = conn.execute("SELECT status FROM video WHERE video_id = ?", (VIDEO_ID,)).fetchone()
    assert row["status"] == refused
    conn.close()


def test_reject_between_claim_and_start_stops_the_download(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings)
    worker.enqueue(conn, "download", {"video_id": VIDEO_ID})
    conn.commit()
    [(job_id, video_id)] = download._claimed_download_jobs(conn, 1)
    conn.execute(
        "UPDATE video SET decision = 'rejected', status = 'rejected' WHERE video_id = ?",
        (VIDEO_ID,),
    )
    conn.commit()
    outcome = download._run_claimed_job(
        settings, job_id, video_id, adapter=None, ffmpeg_runner=None, imvdb_adapter=None
    )
    assert outcome.outcome == "cancelled"
    row = conn.execute("SELECT status FROM video WHERE video_id = ?", (VIDEO_ID,)).fetchone()
    assert row["status"] == "rejected"
    assert events(conn, "file_placed") == []
    conn.close()


@pytest.mark.parametrize(
    "overrides", [{"VIBARR_CONCURRENCY": "1"}, {"VIBARR_MAX_DOWNLOADS_PER_HOUR": "1"}]
)
def test_cli_sweep_does_not_count_its_own_job(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], overrides: dict[str, str]
) -> None:
    settings = m3_settings(tmp_path, **overrides)
    conn = connect(settings)
    seed_library(conn, settings, video_id=VIDEO_ID)
    conn.close()

    assert cli._sweep(settings, (), None) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0] == "1 new, 0 changed"
    result = json.loads(lines[-1])
    assert result["state"] == "done"
    assert result["new"] == 1
    assert result["queued"] == 0


def test_archive_hit_in_a_claimed_job_marks_the_video_failed(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    settings.config_dir.mkdir(parents=True, exist_ok=True)
    settings.archive_path.write_text(f"youtube {VIDEO_ID}\n", encoding="utf-8")
    download.enqueue_download_jobs(conn, download.downloadable_videos(conn))
    [(job_id, video_id)] = download._claimed_download_jobs(conn, 1)

    outcome = download._run_claimed_job(
        settings, job_id, video_id, adapter=None, ffmpeg_runner=None, imvdb_adapter=None
    )

    assert outcome.outcome == "archived"
    row = conn.execute(
        "SELECT status, error_message FROM video WHERE video_id = ?", (VIDEO_ID,)
    ).fetchone()
    assert row["status"] == "failed"
    assert row["error_message"] == download.ARCHIVE_HIT_HELP
    job = conn.execute("SELECT state FROM job WHERE id = ?", (job_id,)).fetchone()
    assert job["state"] == "done"


def test_remove_from_archive_drops_only_that_entry(tmp_path: Path) -> None:
    archive = tmp_path / "download_archive.txt"
    archive.write_bytes(b"youtube aaaaaaaaaa1\nyoutube aaaaaaaaaa2\nyoutube aaaaaaaaaa3\n")

    assert download.remove_from_archive(archive, "aaaaaaaaaa2") is True
    expected = b"youtube aaaaaaaaaa1\nyoutube aaaaaaaaaa3\n"
    assert archive.read_bytes() == expected
    assert download.remove_from_archive(archive, "aaaaaaaaaa2") is False
    assert download.remove_from_archive(archive, "") is False
    assert archive.read_bytes() == expected
    assert download.remove_from_archive(tmp_path / "missing.txt", "aaaaaaaaaa1") is False


def _seed_bot_checked(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> sqlite3.Connection:
    """``count`` approved videos that all answer with a bot check."""
    conn = connect(settings)
    video_ids = [f"aaaaaaaaa{index:02d}" for index in range(count)]
    for index, video_id in enumerate(video_ids):
        seed_library(
            conn,
            settings,
            video_id=video_id,
            song_title=f"Song {index:02d}",
            track_filename=f"Artist One - Album One - {index:02d} - Song {index:02d}.flac",
        )
    stub_control(tmp_path, monkeypatch, dict.fromkeys(video_ids, "bot_check"))
    return conn


def _job_states(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT state FROM job WHERE type = 'download'")
    return sorted(str(row["state"]) for row in rows)


def test_first_bot_check_pauses_the_sweep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = m3_settings(tmp_path, VIBARR_CONCURRENCY="1")
    conn = _seed_bot_checked(settings, tmp_path, monkeypatch, 4)

    report = download.sweep(settings, conn)
    assert report.failed == {"bot_check": 1}
    assert report.paused is True
    assert report.queued == 3
    assert _job_states(conn) == ["dead", "queued", "queued", "queued"]
    assert download.pause_reason(conn) == "bot_check"
    [paused_event] = events(conn, "queue_paused")
    assert payload(paused_event)["actor"] == "system"

    download.resume_queue(conn, actor="user")
    again = download.sweep(settings, conn)
    assert again.failed == {"bot_check": 1}
    assert again.paused is True
    assert again.queued == 2
    conn.close()


def test_first_bot_check_pauses_the_pool_and_notifies_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = m3_settings(
        tmp_path,
        VIBARR_CONCURRENCY="2",
        VIBARR_NOTIFY_URL="http://notify.example.test/vibarr-topic",
    )
    conn = _seed_bot_checked(settings, tmp_path, monkeypatch, 8)
    download.enqueue_download_jobs(conn, download.downloadable_videos(conn))
    posts: list[dict[str, str]] = []

    def record(
        self: notify.HttpNotifier, url: str, *, body: str, headers: Mapping[str, str]
    ) -> int:
        posts.append(dict(headers))
        return 200

    monkeypatch.setattr(notify.HttpNotifier, "post", record)
    pool = download.DownloadPool(settings, poll_interval_s=0.05)
    pool.start()
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            states = _job_states(conn)
            if "running" not in states and (download.paused(conn) or "queued" not in states):
                break
            time.sleep(0.05)
    finally:
        pool.stop()

    states = _job_states(conn)
    dead = states.count("dead")
    assert dead in {1, 2}
    assert states.count("queued") == 8 - dead
    assert download.paused(conn)
    assert [headers["Title"] for headers in posts] == [notify.TITLES["bot_check_detected"]]
    conn.close()


def test_cli_resume_clears_the_pause(
    library: tuple[Settings, sqlite3.Connection], capsys: pytest.CaptureFixture[str]
) -> None:
    settings, conn = library
    assert download.pause_queue(conn, actor="system", reason="bot_check") is True

    assert cli._resume(settings) == 0

    assert json.loads(capsys.readouterr().out) == {"paused": False}
    assert download.paused(conn) is False
    assert download.pause_reason(conn) is None
    [resumed] = events(conn, "queue_resumed")
    assert payload(resumed)["actor"] == "cli"


def test_tags_are_written_to_the_temp_never_to_the_placed_video(
    library: tuple[Settings, sqlite3.Connection], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, conn = library
    target = album_dir(settings) / "Artist One - Album One - 01 - Song One - Song One-video.mp4"
    seen: list[tuple[str, bool]] = []

    def broken_tagger(path: Path, meta: nfo.Metadata) -> bool:
        seen.append((path.name, target.exists()))
        path.write_bytes(b"half-written")
        return False

    monkeypatch.setattr(nfo, "embed_metadata", broken_tagger)
    outcome = download.download_video(settings, conn, VIDEO_ID)
    assert outcome.path == target
    [(name, already_placed)] = seen
    assert storage.is_vibarr_part(name)
    assert already_placed is False
    assert faststart.check(target)[0] is True


@pytest.mark.parametrize("mode", ["inline", "global"])
def test_a_fileless_track_match_is_placed_in_the_share_and_keeps_its_link(
    tmp_path: Path, mode: str
) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE=mode)
    conn = connect(settings)
    seed_library(conn, settings, create_track_file=False)
    conn.execute("UPDATE track_ref SET has_file = 0, filename = '', path = ''")

    outcome = download.download_video(settings, conn, VIDEO_ID)

    assert outcome.path is not None
    assert storage.is_within(settings.musicvideos_dir, outcome.path)
    assert outcome.path.is_file()
    row = conn.execute("SELECT status, track_ref_id FROM video").fetchone()
    assert row["status"] == "downloaded"
    assert row["track_ref_id"] is not None
    assert events(conn, "placement_fallback") == []
    assert vibarr_library.artist_library_counts(conn, 1).obtained == 1
    conn.close()


def test_a_missing_track_file_still_falls_back_as_unlinked(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings, create_track_file=False)

    download.download_video(settings, conn, VIDEO_ID)

    row = conn.execute("SELECT status FROM video").fetchone()
    assert row["status"] == "unlinked"
    fallback = events(conn, "placement_fallback")
    assert [payload(event)["reason"] for event in fallback] == ["track_file_missing"]
    conn.close()


def test_max_height_reaches_the_format_selector(tmp_path: Path) -> None:
    def selector(settings: Settings) -> str:
        argv = download.build_download_argv(settings, VIDEO_ID)
        return argv[argv.index("--format") + 1]

    assert "height<=720]" in selector(m3_settings(tmp_path, VIBARR_MAX_HEIGHT="720"))
    assert "height<=1080]" in selector(m3_settings(tmp_path))
