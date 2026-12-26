"""Lidarr adapter: parsing, path join, read-only surface and the retry policy."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from vibarr.adapters.base import (
    AdapterError,
    FixtureTransport,
    HttpJsonTransport,
    normalised_url,
)
from vibarr.adapters.lidarr import LidarrAdapter, api_root

FIXTURES = Path(__file__).parent / "fixtures" / "lidarr"


def _adapter() -> LidarrAdapter:
    return LidarrAdapter.from_fixtures(FIXTURES)


def _mock_transport(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_parses_artists_from_fixture() -> None:
    artists = _adapter().artists()
    assert [artist.name for artist in artists] == [
        "Artist One",
        "Artist Two",
        "Artist Three",
        "Artist Four",
    ]
    first = artists[0]
    assert first.total_track_count == 3
    assert first.id == 1
    assert first.mbid == "00000000-0000-0000-0000-000000000001"
    assert first.monitored is True
    assert first.track_file_count == 2
    assert [link.name for link in first.links] == ["youtube", "discogs"]
    assert artists[3].monitored is False


def test_tracks_join_paths_and_drop_fileless() -> None:
    tracks = _adapter().tracks(1)
    assert [track.id for track in tracks] == [11, 12, 13]
    embedded = tracks[0]
    assert embedded.path == (
        "/music/Artist One/Album One (2010)/Artist One - Album One - 01 - Track One.flac"
    )
    joined = tracks[1]
    assert joined.path == (
        "/music/Artist One/Album One (2010)/Artist One - Album One - 02 - Track Two.flac"
    )
    fileless = tracks[2]
    assert fileless.has_file is False
    assert fileless.path is None
    assert joined.duration_ms == 198000  # milliseconds, per the live probe


def test_track_files_and_albums_parse() -> None:
    adapter = _adapter()
    assert adapter.track_files(1) == {
        102: "/music/Artist One/Album One (2010)/Artist One - Album One - 02 - Track Two.flac"
    }
    album = adapter.albums(1)[5]
    assert album.title == "Album One"
    assert album.year == 2010


def test_adapter_surface_is_read_only() -> None:
    adapter = _adapter()
    for mutating in ("post", "put", "patch", "delete", "update", "create", "add"):
        assert not hasattr(adapter, mutating)
    assert callable(adapter.artists)
    assert callable(adapter.tracks)


def test_api_root_is_stable() -> None:
    assert api_root("http://lidarr.example.test:8686") == "http://lidarr.example.test:8686/api/v1"
    assert (
        api_root("http://lidarr.example.test:8686/api/v1/")
        == "http://lidarr.example.test:8686/api/v1"
    )


def test_fixture_missing_raises() -> None:
    transport = FixtureTransport(FIXTURES, {"GET /api/v1/artist": "artist_list.json"})
    adapter = LidarrAdapter("http://lidarr.example.test", "k", transport)
    with pytest.raises(AdapterError) as error:
        adapter.tracks(9)
    assert error.value.error_class == "fixture_missing"


def test_sends_api_key_header() -> None:
    seen: list[httpx.Request] = []
    payload = json.loads((FIXTURES / "artist_list.json").read_text())

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=payload)

    adapter = LidarrAdapter(
        "http://lidarr.example.test:8686",
        "secret-key",
        HttpJsonTransport(client=_mock_transport(handler)),
    )
    assert len(adapter.artists()) == 4
    assert seen[0].headers["X-Api-Key"] == "secret-key"
    assert normalised_url(str(seen[0].url)) == "/api/v1/artist"


def test_retries_transient_status_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("vibarr.adapters.base.random.uniform", lambda low, high: 0.0)
    calls: list[int] = []
    payload = json.loads((FIXTURES / "artist_list.json").read_text())

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(503)
        return httpx.Response(200, json=payload)

    adapter = LidarrAdapter(
        "http://lidarr.example.test", "k", HttpJsonTransport(client=_mock_transport(handler))
    )
    assert len(adapter.artists()) == 4
    assert len(calls) == 3


def test_429_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("vibarr.adapters.base.random.uniform", lambda low, high: 0.0)
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json=[])

    adapter = LidarrAdapter(
        "http://lidarr.example.test", "k", HttpJsonTransport(client=_mock_transport(handler))
    )
    assert adapter.artists() == ()
    assert len(calls) == 2


def test_client_error_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("vibarr.adapters.base.random.uniform", lambda low, high: 0.0)
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(404, json={"message": "not found"})

    adapter = LidarrAdapter(
        "http://lidarr.example.test", "k", HttpJsonTransport(client=_mock_transport(handler))
    )
    with pytest.raises(AdapterError) as error:
        adapter.artists()
    assert error.value.error_class == "http_client"
    assert len(calls) == 1


def test_transport_errors_retry_then_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("vibarr.adapters.base.random.uniform", lambda low, high: 0.0)
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectError("boom", request=request)

    adapter = LidarrAdapter(
        "http://lidarr.example.test", "k", HttpJsonTransport(client=_mock_transport(handler))
    )
    with pytest.raises(AdapterError) as error:
        adapter.artists()
    assert error.value.error_class == "transport"
    assert len(calls) == 3
