"""The track-match rule (VIBARR-17): rejection, human override, restore and deletion."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from m3_fixtures import DEFAULT_TRACK_FILENAME, album_dir, connect, m3_settings, seed_library
from test_discovery import (
    FakeProber,
    FakeYTMusic,
    PlainTitlesYTMusic,
    candidates,
    scripted_enumerator,
    seed_artist,
    seed_channel,
    seed_track,
    videos,
)

from vibarr import discovery, download, library, sync, worker
from vibarr.adapters.base import AdapterError
from vibarr.adapters.lidarr import LidarrAdapter, LidarrAlbum, LidarrArtist, LidarrTrack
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
    ytmusic: FakeYTMusic | PlainTitlesYTMusic | None = None,
) -> discovery.ArtistDiscoveryReport:
    enumerator = (
        scripted_enumerator(videos_output=extra)[0]
        if extra is not None
        else scripted_enumerator()[0]
    )
    sources = discovery.DiscoverySources(
        ytmusic=YtMusicAdapter(ytmusic or FakeYTMusic(), attempts=1),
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


# --------------------------------------------------------------------------- after a sync

SHARE_SIDECARS = (".nfo", ".jpg", "-fanart.jpg", "-thumb.jpg", ".info.json", ".description")


def lidarr_track(
    track_id: int,
    title: str,
    duration_s: int = 214,
    *,
    artist_id: int = 1,
    has_file: bool = False,
    track_file_id: int = 0,
    path: str | None = None,
) -> LidarrTrack:
    return LidarrTrack(
        id=track_id,
        artist_id=artist_id,
        album_id=None,
        mbid=None,
        title=title,
        duration_ms=duration_s * 1000,
        absolute_track_number=1,
        has_file=has_file,
        track_file_id=track_file_id,
        path=path,
    )


def catalogue() -> list[LidarrTrack]:
    """What :func:`seed_catalogue` stores, as Lidarr lists it."""
    return [
        lidarr_track(101, "Song One"),
        lidarr_track(102, "Song Two", 198),
        lidarr_track(103, "Song Three", 245),
    ]


class FakeLidarr(LidarrAdapter):
    """Artists and tracks held in memory; either fetch can be made to fail."""

    def __init__(self, tracks: dict[int, list[LidarrTrack]]) -> None:
        """No transport: every read below is answered from memory."""
        self.track_lists = tracks
        self.listed = set(tracks)
        self.counts: dict[int, int | None] = {key: len(value) for key, value in tracks.items()}
        self.failing_tracks: set[int] = set()
        self.failing_albums: set[int] = set()
        self.artist_calls = 0

    def artists(self) -> tuple[LidarrArtist, ...]:
        self.artist_calls += 1
        return tuple(
            LidarrArtist(
                id=number,
                name={1: "Artist One", 2: "Artist Two"}[number],
                mbid=None,
                sort_name=None,
                monitored=True,
                overview=None,
                links=(),
                track_file_count=1,
                total_track_count=self.counts[number],
            )
            for number in sorted(self.listed)
        )

    def tracks(self, artist_id: int) -> tuple[LidarrTrack, ...]:
        if artist_id in self.failing_tracks:
            raise AdapterError("http_error", "invented track failure")
        return tuple(self.track_lists[artist_id])

    def albums(self, artist_id: int) -> dict[int, LidarrAlbum]:
        if artist_id in self.failing_albums:
            raise AdapterError("http_error", "invented album failure")
        return {}


def link_lidarr(conn: sqlite3.Connection) -> None:
    """Give the seeded rows the ids :class:`FakeLidarr` returns."""
    conn.execute("UPDATE artist SET lidarr_artist_id = id")
    conn.execute("UPDATE track_ref SET lidarr_track_id = id")


def run_sync(
    settings: Settings,
    conn: sqlite3.Connection,
    lidarr: FakeLidarr,
    how: str = "full",
    prober: FakeProber | None = None,
) -> dict[str, int]:
    if how == "single":
        return sync.sync_artist_tracks(settings, conn, 1, lidarr, prober=prober)
    return sync.sync_from_lidarr(settings, conn, lidarr, prober=prober).as_dict()


def seed_video(
    conn: sqlite3.Connection,
    video_id: str,
    title: str,
    *,
    artist_id: int = 1,
    status: str = "discovered",
    decision: str | None = "auto",
    duration_s: int | None = 214,
    path: Path | None = None,
) -> None:
    """One video and its automatic candidate row."""
    now = "2026-12-10T00:00:00Z"
    conn.execute(
        "INSERT INTO video (video_id, artist_id, content_type, title, song_title, duration_s, "
        "status, decision, path, created_at, updated_at) "
        "VALUES (?, ?, 'music_video', ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            video_id,
            artist_id,
            title,
            title,
            duration_s,
            status,
            decision,
            str(path) if path else None,
            now,
            now,
        ),
    )
    seed_candidate(conn, video_id, title, artist_id=artist_id, duration_s=duration_s)


def seed_candidate(
    conn: sqlite3.Connection,
    video_id: str,
    title: str,
    *,
    artist_id: int = 1,
    duration_s: int | None = 214,
) -> None:
    now = "2026-12-10T00:00:00Z"
    conn.execute(
        "INSERT INTO candidate (artist_id, video_id, source, title, duration_s, score, "
        "signals_json, status, decided_by, created_at, updated_at) "
        "VALUES (?, ?, 'search', ?, ?, 90, '{}', 'auto', 'auto', ?, ?)",
        (artist_id, video_id, title, duration_s, now, now),
    )


def place_files(settings: Settings, video_id: str, name: str = "Stray") -> Path:
    """A video in the share with every sidecar Vibarr writes."""
    directory = settings.musicvideos_dir / "Artist One"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"Artist One - {name}.mp4"
    path.write_bytes(b"video " + video_id.encode())
    for suffix in SHARE_SIDECARS:
        path.with_name(path.stem + suffix).write_bytes(f"sidecar of {video_id}".encode())
    return path


def file_tree(root: Path) -> dict[str, bytes]:
    return {
        str(item.relative_to(root)): item.read_bytes()
        for item in sorted(root.rglob("*"))
        if item.is_file() and not item.name.startswith("vibarr.db")
    }


def rows_of(conn: sqlite3.Connection, table: str) -> list[dict[str, object]]:
    return [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def rejected_without_song_one(settings: Settings, conn: sqlite3.Connection) -> None:
    """Discover while Lidarr does not list "Song One": ``MATCH`` is rejected by the rule."""
    conn.execute("DELETE FROM track_ref WHERE id = 101")
    link_lidarr(conn)
    discover(settings, conn)
    assert videos(conn)[MATCH]["error_class"] == "no_track_match"


def test_a_rejected_video_is_restored_after_its_track_appears(
    ruled: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = ruled
    rejected_without_song_one(settings, conn)

    report = run_sync(settings, conn, FakeLidarr({1: catalogue()}))

    assert report["videos_restored"] == 1
    video = videos(conn)[MATCH]
    assert (video["status"], video["decision"]) == ("discovered", "auto")
    assert (video["error_class"], video["error_message"]) == (None, None)
    assert video["track_ref_id"] is not None
    assert MATCH in {item.video_id for item in download.downloadable_videos(conn)}


def test_a_rejected_video_is_restored_after_the_track_duration_changes(
    ruled: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = ruled
    conn.execute("UPDATE track_ref SET duration_ms = 400000 WHERE id = 101")
    link_lidarr(conn)
    discover(settings, conn)
    assert videos(conn)[MATCH]["error_class"] == "no_track_match"

    report = run_sync(settings, conn, FakeLidarr({1: catalogue()}))

    assert report["videos_restored"] == 1
    assert videos(conn)[MATCH]["track_ref_id"] == 101


@pytest.mark.parametrize("how", ["full", "single"])
@pytest.mark.parametrize("gap", ["track_files_incomplete", "track_count_unknown"])
def test_a_rejected_video_is_restored_when_the_catalogue_has_a_gap(
    ruled: tuple[Settings, sqlite3.Connection],
    caplog: pytest.LogCaptureFixture,
    gap: str,
    how: str,
) -> None:
    settings, conn = ruled
    rejected_without_song_one(settings, conn)
    seed_video(conn, "bbbbbbbbbb1", "Waiting Stray")
    path = place_files(settings, "bbbbbbbbbb2")
    seed_video(conn, "bbbbbbbbbb2", "Placed Stray", status="downloaded", path=path)
    others = {key: dict(videos(conn)[key]) for key in ("bbbbbbbbbb1", "bbbbbbbbbb2")}
    files = file_tree(settings.musicvideos_dir)
    lidarr = FakeLidarr({1: catalogue()})
    if gap == "track_files_incomplete":
        lidarr.track_lists[1].append(lidarr_track(104, "Song Four", has_file=True, track_file_id=9))
        lidarr.counts[1] = 4
    else:
        lidarr.counts[1] = None

    with caplog.at_level(logging.WARNING, logger="vibarr.sync"):
        report = run_sync(settings, conn, lidarr, how)

    counted = (report["videos_restored"], report["videos_rejected"], report["videos_deleted"])
    assert counted == (1, 0, 0)
    video = videos(conn)[MATCH]
    assert (video["status"], video["error_class"]) == ("discovered", None)
    assert {key: dict(videos(conn)[key]) for key in others} == others
    assert file_tree(settings.musicvideos_dir) == files
    skipped = [r for r in caplog.records if getattr(r, "event", None) == "track_rule_skipped"]
    assert [getattr(record, "reason", None) for record in skipped] == [gap]


def test_a_restored_video_is_scored_and_screened_again(
    ruled: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = ruled
    conn.execute("DELETE FROM track_ref WHERE id = 102")
    link_lidarr(conn)
    discover(settings, conn, ytmusic=PlainTitlesYTMusic())
    plain = "aaaaaaaaaa2"
    assert videos(conn)[plain]["error_class"] == "no_track_match"
    prober = FakeProber()

    report = run_sync(settings, conn, FakeLidarr({1: catalogue()}), prober=prober)

    assert report["videos_restored"] == 1
    video = videos(conn)[plain]
    assert (video["status"], video["decision"]) == ("discovered", None)
    assert candidates(conn)[plain]["status"] == "pending"
    assert prober.calls == [plain]


def test_existing_waiting_non_matches_are_rejected_and_their_jobs_cancelled(
    ruled: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = ruled
    link_lidarr(conn)
    rows = {
        "bbbbbbbbbb1": ("discovered", None),
        "bbbbbbbbbb2": ("discovered", "auto"),
        "bbbbbbbbbb3": ("queued", "auto"),
        "bbbbbbbbbb4": ("failed", "auto"),
    }
    for video_id, (status, decision) in rows.items():
        seed_video(conn, video_id, "Stray", status=status, decision=decision)
        worker.enqueue(conn, "download", {"video_id": video_id})
    conn.execute("UPDATE job SET state = 'failed' WHERE payload_json LIKE '%bbbbbbbbbb4%'")

    report = run_sync(settings, conn, FakeLidarr({1: catalogue()}))

    assert report["videos_rejected"] == 4
    for video_id in rows:
        video = videos(conn)[video_id]
        assert (video["status"], video["decision"]) == ("rejected", "rejected")
        assert video["error_class"] == "no_track_match"
    states = [row["state"] for row in rows_of(conn, "job")]
    assert states == ["cancelled"] * 4


def test_a_downloading_or_ignored_video_is_left_alone(
    ruled: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = ruled
    link_lidarr(conn)
    seed_video(conn, "bbbbbbbbbb1", "Stray", status="downloading")
    seed_video(conn, "bbbbbbbbbb2", "Stray", status="ignored")
    before = rows_of(conn, "video")

    report = run_sync(settings, conn, FakeLidarr({1: catalogue()}))

    assert report["videos_rejected"] == 0
    assert rows_of(conn, "video") == before


def test_a_shared_video_that_matches_the_other_artist_is_kept(
    ruled: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = ruled
    seed_artist(conn, artist_id=2, name="Artist Two")
    seed_track(conn, 201, 2, "Shared Song")
    link_lidarr(conn)
    seed_video(conn, "bbbbbbbbbb1", "Shared Song")
    seed_candidate(conn, "bbbbbbbbbb1", "Shared Song", artist_id=2)
    before = rows_of(conn, "video")
    lidarr = FakeLidarr({1: catalogue(), 2: [lidarr_track(201, "Shared Song", artist_id=2)]})

    report = run_sync(settings, conn, lidarr)

    assert report["videos_rejected"] == 0
    assert rows_of(conn, "video") == before


# --------------------------------------------------------------------------- deletion

PLACED = "aaaaaaaaaa1"
PLACED_TITLE = "Artist One - Song One (Official Music Video)"


def place_unmatched(tmp_path: Path, **overrides: str) -> tuple[Settings, sqlite3.Connection, Path]:
    """Download one video with the rule off, then hand back settings with the rule on."""
    overrides = {"VIBARR_OUTPUT_MODE": "global", **overrides}
    off = rule_settings(tmp_path, **{**overrides, "VIBARR_REQUIRE_TRACK_MATCH": "false"})
    conn = connect(off)
    seed_library(conn, off, decision="auto")
    seed_candidate(conn, PLACED, PLACED_TITLE)
    conn.execute("UPDATE candidate SET source = 'ytmusic_omv', channel_role = 'official'")
    link_lidarr(conn)
    assert download.sweep(off, conn).new == 1
    if not download.archive_contains(off.archive_path, PLACED):
        with off.archive_path.open("a", encoding="utf-8") as handle:
            handle.write(f"youtube {PLACED}\n")
    path = Path(str(videos(conn)[PLACED]["path"]))
    return rule_settings(tmp_path, **overrides), conn, path


def listing(settings: Settings, title: str = "Other Song", duration_s: int = 214) -> FakeLidarr:
    """Lidarr lists the placed video's track under ``title``."""
    track = lidarr_track(
        1,
        title,
        duration_s,
        has_file=True,
        track_file_id=1,
        path=str(album_dir(settings) / DEFAULT_TRACK_FILENAME),
    )
    return FakeLidarr({1: [track]})


def media_tree(settings: Settings) -> dict[str, bytes]:
    return {
        f"{root.name}/{name}": data
        for root in (settings.musicvideos_dir, settings.music_dir)
        for name, data in file_tree(root).items()
    }


def sidecars_of(path: Path) -> list[Path]:
    return [
        path.with_name(path.stem + suffix)
        for suffix in SHARE_SIDECARS
        if path.with_name(path.stem + suffix).is_file()
    ]


def assert_nothing_deleted(
    settings: Settings,
    conn: sqlite3.Connection,
    before: tuple[dict[str, bytes], dict[str, object]],
) -> None:
    assert (media_tree(settings), dict(videos(conn)[PLACED])) == before
    assert download.archive_contains(settings.archive_path, PLACED)


def state(
    settings: Settings, conn: sqlite3.Connection
) -> tuple[dict[str, bytes], dict[str, object]]:
    return media_tree(settings), dict(videos(conn)[PLACED])


@pytest.mark.parametrize("profile", ["kodi", "plex", "plex-series"])
def test_deletion_removes_only_the_owned_video_and_its_sidecars(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, profile: str
) -> None:
    settings, conn, path = place_unmatched(tmp_path, VIBARR_NFO_PROFILE=profile)
    other = place_files(settings, "bbbbbbbbbb1", "Keeper")
    path.with_name(path.stem + ".srt").write_bytes(b"subtitles")
    (path.parent / "poster.jpg").write_bytes(b"artwork")
    assert (album_dir(settings) / DEFAULT_TRACK_FILENAME).is_file()
    owned = [path, *sidecars_of(path)]
    assert path.with_suffix(".nfo") in owned
    before = media_tree(settings)

    with caplog.at_level(logging.WARNING, logger="vibarr.track_rule"):
        report = run_sync(settings, conn, listing(settings))

    assert report["videos_deleted"] == 1
    gone = {
        f"{settings.musicvideos_dir.name}/{item.relative_to(settings.musicvideos_dir)}"
        for item in owned
    }
    assert media_tree(settings) == {k: v for k, v in before.items() if k not in gone}
    assert other.is_file()
    row = videos(conn)[PLACED]
    assert (row["status"], row["decision"]) == ("rejected", "rejected")
    assert (row["error_class"], row["path"]) == ("no_track_match", None)
    assert not download.archive_contains(settings.archive_path, PLACED)
    expected = {"artist": "Artist One", "title": PLACED_TITLE, "path": str(path)}
    (record,) = [r for r in caplog.records if getattr(r, "event", None) == "track_rule_deleted"]
    assert {key: getattr(record, key) for key in expected} == expected
    assert getattr(record, "video_id", None) == PLACED
    event = conn.execute("SELECT * FROM event WHERE kind = 'track_rule_deleted'").fetchone()
    assert event["video_id"] == PLACED
    payload = json.loads(str(event["payload_json"]))
    assert {key: payload[key] for key in expected} == expected
    assert library.artist_library_counts(conn, 1).obtained == 0
    conn.close()


@pytest.mark.parametrize("at_link", ["own_link", "link_to_another_video", "real_file"])
def test_deletion_removes_only_the_owned_album_link(tmp_path: Path, at_link: str) -> None:
    settings, conn, path = place_unmatched(tmp_path, VIBARR_OUTPUT_MODE="symlink")
    event = conn.execute("SELECT * FROM event WHERE kind = 'symlink_created'").fetchone()
    link = Path(json.loads(str(event["payload_json"]))["link_path"])
    assert link.parent == album_dir(settings)
    assert link.is_symlink()
    audio = album_dir(settings) / DEFAULT_TRACK_FILENAME
    audio_bytes = audio.read_bytes()
    second = place_files(settings, "bbbbbbbbbb1", "Second")
    if at_link == "link_to_another_video":
        seed_video(
            conn,
            "bbbbbbbbbb1",
            "Second",
            status="downloaded",
            decision="approved",
            path=second,
        )
        link.unlink()
        link.symlink_to(second)
    elif at_link == "real_file":
        link.unlink()
        link.write_bytes(b"a real file")
    destination = os.readlink(link) if link.is_symlink() else None
    owned = [path, *sidecars_of(path)]

    run_sync(settings, conn, listing(settings))

    if at_link == "own_link":
        assert not os.path.lexists(link)
    elif at_link == "link_to_another_video":
        assert os.readlink(link) == destination
        assert second.is_file()
    else:
        assert link.read_bytes() == b"a real file"
    assert audio.read_bytes() == audio_bytes
    assert not any(item.exists() for item in owned)
    row = videos(conn)[PLACED]
    assert (row["status"], row["error_class"]) == ("rejected", "no_track_match")
    conn.close()


def test_a_sidecar_that_names_another_video_is_kept(tmp_path: Path) -> None:
    settings, conn, path = place_unmatched(tmp_path)
    named = [path.with_suffix(".nfo"), path.with_name(path.stem + ".info.json")]
    for sidecar in named:
        sidecar.write_bytes(b"describes bbbbbbbbbb1")

    run_sync(settings, conn, listing(settings))

    assert not path.exists()
    assert sidecars_of(path) == named
    conn.close()


def test_a_second_run_is_a_no_op(tmp_path: Path) -> None:
    settings, conn, _ = place_unmatched(tmp_path)

    def snapshot() -> tuple[object, ...]:
        events = conn.execute("SELECT COUNT(*) FROM event").fetchone()[0]
        return rows_of(conn, "video"), rows_of(conn, "candidate"), events, media_tree(settings)

    assert run_sync(settings, conn, listing(settings))["videos_deleted"] == 1
    before = snapshot()

    report = run_sync(settings, conn, listing(settings))

    assert report["videos_deleted"] == 0
    assert snapshot() == before
    conn.close()


@pytest.mark.parametrize(
    "case",
    [
        "fetch_failed",
        "album_fetch_failed",
        "later_artist_failed",
        "zero_tracks",
        "short_list",
        "count_unknown",
        "trackfile_missing",
    ],
)
def test_nothing_is_deleted_when_the_sync_is_not_trusted(tmp_path: Path, case: str) -> None:
    settings, conn, _ = place_unmatched(tmp_path)
    # The stored catalogue no longer matches either, so only the safety check protects the file.
    conn.execute("UPDATE track_ref SET title = 'Other Song'")
    before = state(settings, conn)
    lidarr = listing(settings)
    if case == "fetch_failed":
        lidarr.failing_tracks.add(1)
    elif case == "album_fetch_failed":
        lidarr.failing_albums.add(1)
    elif case == "later_artist_failed":
        lidarr.track_lists[2] = [lidarr_track(201, "Elsewhere", artist_id=2)]
        lidarr.listed.add(2)
        lidarr.counts[2] = 1
        lidarr.failing_tracks.add(2)
    elif case == "zero_tracks":
        lidarr.track_lists[1] = []
        lidarr.counts[1] = 0
    elif case == "short_list":
        lidarr.counts[1] = 2
    elif case == "count_unknown":
        lidarr.counts[1] = None
    else:
        lidarr.track_lists[1].append(lidarr_track(2, "Elsewhere", has_file=True, track_file_id=9))
        lidarr.counts[1] = 2

    if case.endswith("failed"):
        with pytest.raises(AdapterError):
            run_sync(settings, conn, lidarr)
    else:
        assert run_sync(settings, conn, lidarr)["videos_deleted"] == 0

    assert_nothing_deleted(settings, conn, before)
    conn.close()


@pytest.mark.parametrize("how", ["full", "single"])
def test_nothing_is_deleted_when_the_artist_is_gone_from_lidarr(tmp_path: Path, how: str) -> None:
    settings, conn, _ = place_unmatched(tmp_path)
    conn.execute("UPDATE track_ref SET title = 'Other Song'")
    before = state(settings, conn)
    lidarr = listing(settings)
    lidarr.listed.clear()

    assert run_sync(settings, conn, lidarr, how)["videos_deleted"] == 0

    assert_nothing_deleted(settings, conn, before)
    conn.close()


@pytest.mark.parametrize("how", ["approve", "relink", "relink_v081"])
def test_a_video_a_human_approved_or_relinked_is_not_deleted(tmp_path: Path, how: str) -> None:
    settings, conn, _ = place_unmatched(tmp_path)
    if how == "approve":
        routes_videos.approve_video(conn, PLACED)
    elif how == "relink":
        routes_videos.relink_video(conn, PLACED, 1)
    else:
        # An older version linked it; only the event survives a later version note.
        discovery.record_event(
            conn, kind="video_relinked", artist_id=1, video_id=PLACED, payload={}
        )
        conn.execute("UPDATE video SET version_note = 'something else'")
    before = state(settings, conn)

    assert run_sync(settings, conn, listing(settings))["videos_deleted"] == 0

    assert_nothing_deleted(settings, conn, before)
    conn.close()


@pytest.mark.parametrize("unknown", ["video", "track"])
def test_an_unknown_duration_never_deletes_a_file(tmp_path: Path, unknown: str) -> None:
    settings, conn, _ = place_unmatched(tmp_path)
    if unknown == "video":
        conn.execute("UPDATE video SET duration_s = NULL")
        conn.execute("UPDATE candidate SET duration_s = NULL")
    before = state(settings, conn)
    lidarr = listing(settings, "Song One", 214 if unknown == "video" else 0)

    assert run_sync(settings, conn, lidarr)["videos_deleted"] == 0

    assert_nothing_deleted(settings, conn, before)
    conn.close()


def test_an_unlinked_video_with_a_track_match_is_kept(tmp_path: Path) -> None:
    settings, conn, _ = place_unmatched(tmp_path)
    conn.execute("UPDATE video SET status = 'unlinked'")
    before = state(settings, conn)

    assert run_sync(settings, conn, listing(settings, "Song One"))["videos_deleted"] == 0

    assert_nothing_deleted(settings, conn, before)
    conn.close()


def test_a_linked_video_that_still_matches_is_not_moved_or_changed(tmp_path: Path) -> None:
    settings, conn, _ = place_unmatched(tmp_path)
    before = state(settings, conn)

    report = run_sync(settings, conn, listing(settings, "Song One"))

    assert (report["videos_deleted"], report["videos_rejected"]) == (0, 0)
    assert_nothing_deleted(settings, conn, before)
    conn.close()


def test_an_inline_video_is_never_deleted(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    settings, conn, path = place_unmatched(tmp_path, VIBARR_OUTPUT_MODE="inline")
    assert path.parent == album_dir(settings)
    before = state(settings, conn)

    with caplog.at_level(logging.WARNING, logger="vibarr.track_rule"):
        report = run_sync(settings, conn, listing(settings))

    assert report["videos_deleted"] == 0
    assert_nothing_deleted(settings, conn, before)
    kept = [r for r in caplog.records if getattr(r, "event", None) == "track_rule_kept"]
    assert [getattr(record, "reason", None) for record in kept] == ["outside_share"]
    conn.close()


def test_a_path_shared_with_another_video_is_kept(tmp_path: Path) -> None:
    settings, conn, path = place_unmatched(tmp_path)
    seed_video(conn, "bbbbbbbbbb1", "Twin", status="downloaded", decision="approved", path=path)
    before = state(settings, conn)

    assert run_sync(settings, conn, listing(settings))["videos_deleted"] == 0

    assert_nothing_deleted(settings, conn, before)
    conn.close()


def test_an_unavailable_share_changes_nothing(tmp_path: Path) -> None:
    settings, conn, _ = place_unmatched(tmp_path)
    away = tmp_path / "unmounted"
    settings.musicvideos_dir.rename(away)
    before = dict(videos(conn)[PLACED])
    files = file_tree(away)

    assert run_sync(settings, conn, listing(settings))["videos_deleted"] == 0

    assert dict(videos(conn)[PLACED]) == before
    assert file_tree(away) == files
    assert download.archive_contains(settings.archive_path, PLACED)
    conn.close()


def test_a_failed_unlink_keeps_the_row_for_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, conn, path = place_unmatched(tmp_path)
    row = dict(videos(conn)[PLACED])
    real_unlink = Path.unlink

    def refuse(self: Path, missing_ok: bool = False) -> None:
        if self == path:
            raise OSError("invented failure")
        real_unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "unlink", refuse)
        assert run_sync(settings, conn, listing(settings))["videos_deleted"] == 0
    assert path.is_file()
    assert dict(videos(conn)[PLACED]) == row

    assert run_sync(settings, conn, listing(settings))["videos_deleted"] == 1
    assert not path.exists()
    conn.close()


def test_a_shared_video_is_kept_while_the_other_artist_is_not_synced(tmp_path: Path) -> None:
    settings, conn, _ = place_unmatched(tmp_path)
    seed_artist(conn, artist_id=2, name="Artist Two")
    conn.execute("UPDATE artist SET lidarr_artist_id = 2 WHERE id = 2")
    seed_candidate(conn, PLACED, PLACED_TITLE, artist_id=2)
    before = state(settings, conn)

    assert run_sync(settings, conn, listing(settings), "single")["videos_deleted"] == 0

    assert_nothing_deleted(settings, conn, before)
    conn.close()


def test_a_deleted_video_returns_when_its_track_appears(tmp_path: Path) -> None:
    settings, conn, path = place_unmatched(tmp_path)
    assert run_sync(settings, conn, listing(settings))["videos_deleted"] == 1

    assert run_sync(settings, conn, listing(settings, "Song One"))["videos_restored"] == 1
    assert download.sweep(settings, conn).new == 1

    assert videos(conn)[PLACED]["status"] == "downloaded"
    assert path.is_file()
    conn.close()


@pytest.mark.parametrize("how", ["full", "single"])
def test_rule_off_changes_nothing_and_deletes_nothing(tmp_path: Path, how: str) -> None:
    _, conn, _ = place_unmatched(tmp_path)
    off = rule_settings(tmp_path, VIBARR_REQUIRE_TRACK_MATCH="false", VIBARR_OUTPUT_MODE="global")
    seed_video(conn, "bbbbbbbbbb1", "Waiting Stray")
    before = rows_of(conn, "video"), rows_of(conn, "candidate"), media_tree(off)
    lidarr = listing(off)

    report = run_sync(off, conn, lidarr, how)

    assert (rows_of(conn, "video"), rows_of(conn, "candidate"), media_tree(off)) == before
    assert (report["videos_rejected"], report["videos_deleted"]) == (0, 0)
    if how == "single":
        assert lidarr.artist_calls == 0
    conn.close()
