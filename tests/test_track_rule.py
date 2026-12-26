"""The track-match rule (VIBARR-17): rejection, human override, restore and deletion."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from m3_fixtures import connect, m3_settings, seed_library
from test_discovery import (
    FakeProber,
    FakeYTMusic,
    candidates,
    scripted_enumerator,
    seed_artist,
    seed_channel,
    seed_track,
    videos,
)

from vibarr import discovery, download
from vibarr.adapters.ytdlp import ProcessOutcome, YtDlpAdapter
from vibarr.adapters.ytmusic import YtMusicAdapter
from vibarr.api import routes_videos
from vibarr.api.app import create_app
from vibarr.config import Settings

API_KEY = "test-api-key"
#: In the YouTube Music fixture, but no seeded track is called "Song Five".
NON_MATCH = "aaaaaaaaaa5"
MATCH = "aaaaaaaaaa1"
EXTRA = "aaaaaaaaaa8"


def rule_settings(tmp_path: Path, **overrides: str) -> Settings:
    return m3_settings(tmp_path, **{"VIBARR_REQUIRE_TRACK_MATCH": "true", **overrides})


def seed_catalogue(conn: sqlite3.Connection) -> None:
    seed_artist(conn, backfill_depth=10)
    seed_channel(conn)
    seed_track(conn, 101, 1, "Song One")
    seed_track(conn, 102, 1, "Song Two", duration_s=198)
    seed_track(conn, 103, 1, "Song Three", duration_s=245)


def discover(
    settings: Settings,
    conn: sqlite3.Connection,
    artist_id: int = 1,
    *,
    extra: str | None = None,
    prober: FakeProber | None = None,
) -> discovery.ArtistDiscoveryReport:
    enumerator = (
        scripted_enumerator(videos_output=extra)[0]
        if extra is not None
        else scripted_enumerator()[0]
    )
    sources = discovery.DiscoverySources(
        ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1),
        enumerator=enumerator,
        prober=prober,
    )
    return discovery.discover_artist(settings, conn, artist_id, sources=sources)


@pytest.fixture
def ruled(tmp_path: Path) -> Iterator[tuple[Settings, sqlite3.Connection]]:
    settings = rule_settings(tmp_path)
    conn = connect(settings)
    seed_catalogue(conn)
    yield settings, conn
    conn.close()


def test_a_non_match_is_rejected_and_not_queued(
    ruled: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = ruled
    discover(settings, conn)
    video = videos(conn)[NON_MATCH]
    assert (video["status"], video["decision"]) == ("rejected", "rejected")
    assert video["error_class"] == "no_track_match"
    assert candidates(conn)[NON_MATCH]["decided_by"] == "auto"
    _, pending = routes_videos.select_videos(conn, pending_only=True)
    assert NON_MATCH not in {str(row["video_id"]) for row in pending}
    assert NON_MATCH not in {item.video_id for item in download.downloadable_videos(conn)}
    assert videos(conn)[MATCH]["error_class"] is None


def test_the_reason_is_visible_in_the_api_and_the_ui(
    ruled: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = ruled
    discover(settings, conn)
    with TestClient(create_app(settings)) as client:
        body = client.get(f"/api/videos/{NON_MATCH}", headers={"X-Api-Key": API_KEY}).json()
        page = client.get("/ui/videos")
    assert body["error_class"] == "no_track_match"
    assert body["error_message"]
    assert page.status_code == 200
    assert "no_track_match" in page.text


def test_an_unknown_duration_is_rejected(ruled: tuple[Settings, sqlite3.Connection]) -> None:
    settings, conn = ruled
    discover(settings, conn, extra=f"{EXTRA}|Artist One - Song One (Official Video)|5000|NA\n")
    assert videos(conn)[EXTRA]["error_class"] == "no_track_match"


def test_a_low_confidence_match_is_not_a_rule_rejection(
    ruled: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = ruled
    discover(settings, conn, extra=f"{EXTRA}|Artist One - Song One (Official Video)|5000|229\n")
    video = videos(conn)[EXTRA]
    assert video["error_class"] is None
    assert video["track_ref_id"] is None


@pytest.mark.parametrize(("rule", "probed"), [("false", True), ("true", False)])
def test_a_non_match_is_never_probed(tmp_path: Path, rule: str, probed: bool) -> None:
    settings = rule_settings(tmp_path, VIBARR_REQUIRE_TRACK_MATCH=rule)
    conn = connect(settings)
    seed_catalogue(conn)
    # "Song Two" would be auto-accepted, so it is the row a probe would be spent on.
    conn.execute("DELETE FROM track_ref WHERE id = 102")
    prober = FakeProber()
    discover(settings, conn, prober=prober)
    assert ("aaaaaaaaaa2" in prober.calls) is probed
    conn.close()


def test_a_non_match_under_a_second_artist_leaves_the_owners_video_alone(
    ruled: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = ruled
    discover(settings, conn)
    owned = dict(videos(conn)[MATCH])
    seed_artist(conn, artist_id=2, name="Artist Two")
    seed_channel(conn, 2)
    seed_track(conn, 201, 2, "Another Song")

    discover(settings, conn, 2)

    assert dict(videos(conn)[MATCH]) == owned
    second = conn.execute(
        "SELECT status FROM candidate WHERE artist_id = 2 AND video_id = ?", (MATCH,)
    ).fetchone()
    assert second["status"] == "rejected"


def test_rule_off_discovers_exactly_as_before(tmp_path: Path) -> None:
    settings = rule_settings(tmp_path, VIBARR_REQUIRE_TRACK_MATCH="false")
    conn = connect(settings)
    seed_catalogue(conn)
    discover(settings, conn)
    video = videos(conn)[NON_MATCH]
    assert video["status"] == "discovered"
    assert video["error_class"] is None
    assert video["error_message"] is None
    conn.close()


def test_human_approval_survives_discovery_and_downloads(
    ruled: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = ruled
    discover(settings, conn)
    routes_videos.approve_video(conn, NON_MATCH)

    discover(settings, conn)
    discover(settings, conn)

    video = videos(conn)[NON_MATCH]
    assert video["decision"] == "approved"
    assert (video["error_class"], video["error_message"]) == (None, None)
    download.sweep(settings, conn)
    path = videos(conn)[NON_MATCH]["path"]
    assert path is not None and Path(path).is_file()


def test_a_relink_overrides_the_rule_and_survives_discovery(
    ruled: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = ruled
    discover(settings, conn)

    routes_videos.relink_video(conn, NON_MATCH, 101)

    video = videos(conn)[NON_MATCH]
    assert (video["status"], video["decision"], video["track_ref_id"]) == ("discovered", None, 101)
    assert video["error_class"] is None
    assert candidates(conn)[NON_MATCH]["status"] == "pending"

    discover(settings, conn)

    assert dict(videos(conn)[NON_MATCH]) == dict(video)
    _, pending = routes_videos.select_videos(conn, pending_only=True)
    assert NON_MATCH in {str(row["video_id"]) for row in pending}


def test_a_human_reject_replaces_the_rule_reason(
    ruled: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = ruled
    discover(settings, conn)

    routes_videos.reject_video(conn, NON_MATCH)
    discover(settings, conn)

    video = videos(conn)[NON_MATCH]
    assert video["decision"] == "rejected"
    assert (video["error_class"], video["error_message"]) == (None, None)


def test_a_queued_non_match_is_rejected_when_claimed(tmp_path: Path) -> None:
    settings = rule_settings(tmp_path)
    conn = connect(settings)
    video_id = seed_library(conn, settings, decision="auto", with_track=False)

    def explode(argv: list[str], timeout_s: float) -> ProcessOutcome:
        if "--version" in argv:
            return ProcessOutcome(returncode=0, stdout="2026.12.06", stderr="")
        raise AssertionError("yt-dlp must not run for a refused video")

    adapter = YtDlpAdapter(settings, runner=explode)  # type: ignore[arg-type]
    report = download.sweep(settings, conn, adapter=adapter)

    assert report.new == 0
    job = conn.execute("SELECT state FROM job WHERE type = 'download'").fetchone()
    assert job["state"] == "cancelled"
    video = videos(conn)[video_id]
    assert (video["status"], video["error_class"]) == ("rejected", "no_track_match")
    conn.close()


def test_a_matching_video_downloads_with_the_rule_on(tmp_path: Path) -> None:
    settings = rule_settings(tmp_path)
    conn = connect(settings)
    video_id = seed_library(conn, settings, decision="auto")
    report = download.sweep(settings, conn)
    assert report.new == 1
    assert videos(conn)[video_id]["status"] == "downloaded"
    conn.close()
