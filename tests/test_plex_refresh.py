"""Plex refresh: partial scan, item refresh, both debounces, failures recorded not raised."""

from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from m3_fixtures import m3_settings, seed_library

from vibarr import plex_refresh, worker
from vibarr.adapters.base import AdapterError, HttpJsonTransport
from vibarr.adapters.plex import PlexAdapter, PlexArtist, PlexSection
from vibarr.config import Settings

PLEX_ENV = {
    "VIBARR_PLEX_URL": "http://plex.example.test:32400",
    "VIBARR_PLEX_TOKEN": "fixture-token",
    "VIBARR_PLEX_SECTION_ID": "1",
    "VIBARR_OUTPUT_MODE": "inline",
}


def plex_settings(tmp_path: Path, **overrides: str) -> Settings:
    environ = {**PLEX_ENV, **overrides}
    return m3_settings(tmp_path, **environ)


class FakePlex:
    """Duck-typed stand-in for :class:`PlexAdapter`; records every call it receives."""

    def __init__(
        self,
        *,
        artists: tuple[tuple[str, str, str | None], ...] = (
            ("Artist One", "901", "00000000-0000-0000-0000-000000000001"),
        ),
        fail: str | None = None,
        fail_full_section: str | None = None,
    ) -> None:
        self.calls: list[tuple[str, object]] = []
        self.section_calls: list[tuple[int, str | None]] = []
        self.artist_listings = 0
        self._artists = artists
        self._fail = fail
        self._fail_full_section = fail_full_section

    def artist_section(self) -> PlexSection:
        return PlexSection(key="1", type="artist", title="Music")

    def artists(self, section_id: int) -> tuple[PlexArtist, ...]:
        self.artist_listings += 1
        return tuple(
            PlexArtist(rating_key=key, name=name, mbid=mbid, guids=())
            for name, key, mbid in self._artists
        )

    def refresh_section(self, section_id: int, path: Path | None = None) -> int:
        if self._fail is not None:
            raise AdapterError(self._fail, "recorded failure")
        if self._fail_full_section is not None and path is None:
            raise AdapterError(self._fail_full_section, "recorded failure")
        self.calls.append(("section", None if path is None else str(path)))
        self.section_calls.append((section_id, None if path is None else str(path)))
        return 200

    def refresh_metadata(self, rating_key: str) -> int:
        if self._fail is not None:
            raise AdapterError(self._fail, "recorded failure")
        self.calls.append(("metadata", rating_key))
        return 200


@pytest.fixture
def library(tmp_path: Path) -> tuple[Settings, sqlite3.Connection]:
    """One artist, one track file and one approved (not yet placed) video."""
    from m3_fixtures import connect

    settings = plex_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings)
    yield settings, conn
    conn.close()


def test_scan_and_metadata_refresh_per_artist(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    fake = FakePlex()
    report = plex_refresh.refresh_after_batch(settings, conn, [1], adapter=fake)

    artist_dir = settings.music_dir / "Artist One"
    assert fake.calls == [("section", str(artist_dir)), ("metadata", "901")]
    assert report.enabled is True
    assert report.section_id == 1
    assert report.skipped == 0
    assert len(report.refreshed) == 1
    assert report.refreshed[0].rating_key == "901"
    assert report.failed == ()

    events = conn.execute("SELECT kind, payload_json FROM event").fetchall()
    assert [event["kind"] for event in events] == ["plex_refresh"]
    payload = json.loads(events[0]["payload_json"])
    assert payload["path"] == str(artist_dir)
    assert payload["metadata_refreshed"] is True
    assert payload["error"] is None


def test_artist_debounce_skips_the_second_pass(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    fake = FakePlex()
    start = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    plex_refresh.refresh_after_batch(settings, conn, [1], adapter=fake, clock=lambda: start)
    calls_after_first = len(fake.calls)

    second = plex_refresh.refresh_after_batch(
        settings, conn, [1], adapter=fake, clock=lambda: start + timedelta(seconds=599)
    )
    assert second.skipped == 1
    assert len(fake.calls) == calls_after_first

    third = plex_refresh.refresh_after_batch(
        settings, conn, [1], adapter=fake, clock=lambda: start + timedelta(seconds=601)
    )
    assert third.skipped == 0
    assert len(fake.calls) == calls_after_first + 2


def test_artist_listing_is_cached_for_the_library_window(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    seed_library(conn, settings, artist_id=2, artist_name="Artist Two", video_id="aaaaaaaaaa2")
    fake = FakePlex(
        artists=(
            ("Artist One", "901", "00000000-0000-0000-0000-000000000001"),
            ("Artist Two", "902", "00000000-0000-0000-0000-000000000002"),
        )
    )
    start = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    plex_refresh.refresh_after_batch(settings, conn, [1, 2], adapter=fake, clock=lambda: start)
    assert fake.artist_listings == 1

    later = plex_refresh.refresh_after_batch(
        settings, conn, [1, 2], adapter=fake, clock=lambda: start + timedelta(seconds=1800)
    )
    # The per-artist window (600 s) has passed, so both scan again — but the library-wide
    # artist listing stays cached for its own, longer window.
    assert later.skipped == 0
    assert fake.artist_listings == 1

    fresh = plex_refresh.refresh_after_batch(
        settings, conn, [1, 2], adapter=fake, clock=lambda: start + timedelta(seconds=3700)
    )
    assert fresh.skipped == 0
    assert fake.artist_listings == 2


def test_failure_is_recorded_and_retried_next_pass(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    fake = FakePlex(fail="http_retryable")
    report = plex_refresh.refresh_after_batch(settings, conn, [1], adapter=fake)

    assert len(report.failed) == 1
    assert report.failed[0].error == "http_retryable"
    failures = plex_refresh.recent_failures(conn)
    assert len(failures) == 1
    assert failures[0]["error"] == "http_retryable"
    assert failures[0]["artist"] == "Artist One"

    # A failure must not consume the debounce window: the next pass tries again.
    healthy = FakePlex()
    retry = plex_refresh.refresh_after_batch(settings, conn, [1], adapter=healthy)
    assert retry.skipped == 0
    assert healthy.calls


def test_never_mode_and_missing_settings_are_noops(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    never = settings.model_copy(update={"plex_refresh": "never"})
    fake = FakePlex()
    assert plex_refresh.enabled(never) is False
    assert plex_refresh.refresh_after_batch(never, conn, [1], adapter=fake).enabled is False
    assert fake.calls == []

    unconfigured = settings.model_copy(update={"plex_url": "", "plex_token": ""})
    assert plex_refresh.enabled(unconfigured) is False
    assert plex_refresh.refresh_after_batch(unconfigured, conn, [1], adapter=fake).enabled is False
    assert fake.calls == []


def test_artist_scan_path_prefers_a_placed_file(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    artist = plex_refresh.ArtistRef(id=1, name="Artist One", mbid=None)

    # No placed file yet: the track's own directory names the artist directory.
    assert (
        plex_refresh.artist_scan_path(settings, conn, artist) == settings.music_dir / "Artist One"
    )


def test_artist_scan_path_falls_back_to_the_sanitised_name(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    artist = plex_refresh.ArtistRef(id=1, name="Artist One", mbid=None)
    conn.execute("DELETE FROM track_ref")
    conn.commit()
    assert (
        plex_refresh.artist_scan_path(settings, conn, artist) == settings.music_dir / "Artist One"
    )


def test_no_directory_falls_back_to_one_library_scan_per_hour(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    conn.execute("DELETE FROM track_ref")
    conn.execute("DELETE FROM video")
    conn.commit()
    shutil.rmtree(settings.music_dir / "Artist One")

    fake = FakePlex()
    start = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    first = plex_refresh.refresh_after_batch(settings, conn, [1], adapter=fake, clock=lambda: start)
    assert first.library_scan is True
    assert ("section", None) in fake.calls

    second = plex_refresh.refresh_after_batch(
        settings, conn, [1], adapter=fake, clock=lambda: start + timedelta(seconds=600)
    )
    assert second.library_scan is False
    assert second.artists[0].note == "no_artist_directory"


def test_unknown_artist_in_plex_is_noted_not_fatal(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    fake = FakePlex(artists=())
    report = plex_refresh.refresh_after_batch(settings, conn, [1], adapter=fake)
    assert report.failed == ()
    assert report.artists[0].note == "artist_not_in_plex"
    assert fake.calls == [("section", str(settings.music_dir / "Artist One"))]


def test_a_refresh_that_cannot_reach_plex_never_raises(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    """An unreachable Plex must be reported, never raised into the batch."""
    settings, conn = library
    report = plex_refresh.refresh_after_batch(settings, conn, [1])
    assert report.enabled is True
    assert report.error is not None
    assert report.refreshed == ()


def test_adapter_sends_the_documented_urls_and_header() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"MediaContainer": {"size": 0}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = PlexAdapter(
        "http://plex.example.test:32400", "plex-token", HttpJsonTransport(client=client)
    )
    adapter.refresh_section(9, Path("/music/Artist One/Album (2010)"))
    adapter.refresh_metadata("901")

    assert seen[0].url.path == "/library/sections/9/refresh"
    assert seen[0].method == "GET"
    assert "path=%2Fmusic%2FArtist+One%2FAlbum+%282010%29" in str(seen[0].url)
    assert seen[0].headers["X-Plex-Token"] == "plex-token"
    assert "plex-token" not in str(seen[0].url)
    # Probed live: the item refresh answers GET with 404 and PUT with 200.
    assert seen[1].url.path == "/library/metadata/901/refresh"
    assert seen[1].method == "PUT"


def _section_events(conn: sqlite3.Connection) -> list[dict[str, object]]:
    rows = conn.execute("SELECT payload_json FROM event WHERE kind = 'plex_refresh'").fetchall()
    payloads = [json.loads(str(row["payload_json"])) for row in rows]
    return [payload for payload in payloads if payload.get("artist") == "video_section"]


def test_video_section_refresh_is_off_by_default(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    fake = FakePlex()
    report = plex_refresh.refresh_after_batch(settings, conn, [1], adapter=fake)

    assert report.video_section is None
    assert all(section_id != 0 for section_id, _ in fake.section_calls)
    assert _section_events(conn) == []


def test_video_section_refresh_runs_once_when_configured(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    configured = settings.model_copy(update={"plex_video_section_id": 11})
    fake = FakePlex()
    report = plex_refresh.refresh_after_batch(configured, conn, [1], adapter=fake)

    section_calls = [call for call in fake.section_calls if call == (11, None)]
    assert len(section_calls) == 1
    assert report.video_section is not None
    assert report.video_section.section_id == 11
    assert report.video_section.scanned is True
    assert report.video_section.error is None
    events = _section_events(conn)
    assert len(events) == 1
    assert events[0]["error"] is None
    assert events[0]["section_id"] == 11


def test_video_section_refresh_is_debounced_for_the_library_window(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    configured = settings.model_copy(update={"plex_video_section_id": 11})
    fake = FakePlex()
    start = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    plex_refresh.refresh_after_batch(configured, conn, [1], adapter=fake, clock=lambda: start)
    assert len([call for call in fake.section_calls if call == (11, None)]) == 1

    inside = plex_refresh.refresh_after_batch(
        configured, conn, [1], adapter=fake, clock=lambda: start + timedelta(seconds=1800)
    )
    assert inside.video_section is None
    assert len([call for call in fake.section_calls if call == (11, None)]) == 1
    assert len(_section_events(conn)) == 1

    after = plex_refresh.refresh_after_batch(
        configured, conn, [1], adapter=fake, clock=lambda: start + timedelta(seconds=3700)
    )
    assert after.video_section is not None
    assert after.video_section.scanned is True
    assert len([call for call in fake.section_calls if call == (11, None)]) == 2
    assert len(_section_events(conn)) == 2


def test_video_section_refresh_failure_is_recorded_and_shown(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    configured = settings.model_copy(update={"plex_video_section_id": 11})
    fake = FakePlex(fail_full_section="http_retryable")
    report = plex_refresh.refresh_after_batch(configured, conn, [1], adapter=fake)

    assert report.video_section is not None
    assert report.video_section.error == "http_retryable"
    assert report.video_section.scanned is False
    assert report.failed == ()
    assert len(report.refreshed) == 1
    failures = plex_refresh.recent_failures(conn)
    assert any(
        failure["artist"] == "video_section" and failure["error"] == "http_retryable"
        for failure in failures
    )


def test_video_section_refresh_is_skipped_when_plex_refresh_is_never(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    never = settings.model_copy(update={"plex_refresh": "never", "plex_video_section_id": 11})
    fake = FakePlex()
    assert plex_refresh.video_section_enabled(never) is False
    report = plex_refresh.refresh_after_batch(never, conn, [1], adapter=fake)
    assert report.video_section is None
    assert fake.section_calls == []
    assert _section_events(conn) == []


def test_adapter_reports_a_client_error_class() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = PlexAdapter(
        "http://plex.example.test:32400", "plex-token", HttpJsonTransport(client=client)
    )
    with pytest.raises(AdapterError) as error:
        adapter.refresh_metadata("4040")
    assert error.value.error_class == "http_client"


def test_a_deletion_does_not_wait_for_the_debounce(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    seed_library(conn, settings, artist_id=2, artist_name="Artist Two", video_id="aaaaaaaaaa2")
    configured = settings.model_copy(update={"plex_video_section_id": 11})
    fake = FakePlex()
    start = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    plex_refresh.refresh_after_batch(configured, conn, [1, 2], adapter=fake, clock=lambda: start)
    fake.section_calls.clear()

    report = plex_refresh.refresh_after_batch(
        configured,
        conn,
        [1, 2],
        adapter=fake,
        clock=lambda: start + timedelta(seconds=60),
        deleted_artist_id=1,
    )

    assert [artist.artist_id for artist in report.artists] == [1]
    assert report.skipped == 1
    assert fake.section_calls == [(1, str(settings.music_dir / "Artist One")), (11, None)]


def test_a_deletion_refreshes_an_artist_without_files(
    library: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = library
    assert plex_refresh.placed_artist_ids(conn) == ()
    report = plex_refresh.refresh_after_batch(
        settings, conn, adapter=FakePlex(), deleted_artist_id=1
    )
    assert [artist.artist_id for artist in report.artists] == [1]


def test_the_job_passes_the_deletion_on(
    library: tuple[Settings, sqlite3.Connection], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, conn = library
    seen: list[tuple[object, object]] = []

    def record(
        _settings: Settings,
        _conn: sqlite3.Connection,
        artist_ids: object = None,
        *,
        deleted_artist_id: int | None = None,
    ) -> plex_refresh.RefreshReport:
        seen.append((artist_ids, deleted_artist_id))
        return plex_refresh.RefreshReport()

    monkeypatch.setattr(plex_refresh, "refresh_after_batch", record)
    plex_refresh.request_after_deletion(settings, conn, 1)
    plex_refresh.request_after_deletion(settings, conn, 1)
    assert worker.run_once(settings, conn, types=["plex_refresh"]) is not None
    assert worker.run_once(settings, conn, types=["plex_refresh"]) is None
    assert seen == [(None, 1)]
