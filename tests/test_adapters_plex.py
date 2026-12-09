"""Plex adapter: section discovery, Guid → MBID mapping and the read-only surface."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from vibarr.adapters.base import AdapterError, FixtureTransport, HttpJsonTransport
from vibarr.adapters.plex import PlexAdapter, section_key_or_raise

FIXTURES = Path(__file__).parent / "fixtures" / "plex"


def _adapter() -> PlexAdapter:
    return PlexAdapter.from_fixtures(FIXTURES)


def test_sections_and_artist_section() -> None:
    adapter = _adapter()
    sections = adapter.sections()
    assert [(section.key, section.type) for section in sections] == [
        ("1", "artist"),
        ("2", "movie"),
    ]
    artist_section = adapter.artist_section()
    assert artist_section is not None
    assert artist_section.title == "Music"


def test_artists_map_guids_to_mbid() -> None:
    artists = _adapter().artists(1)
    assert [artist.name for artist in artists] == ["Artist Two", "Artist One"]
    assert artists[0].mbid == "00000000-0000-0000-0000-000000000002"
    assert artists[0].rating_key == "901"
    # No mbid:// Guid: the caller must fall back to a name match.
    assert artists[1].mbid is None
    assert "plex://artist/5d0000000000000000000001" in artists[1].guids


def test_section_key_resolution() -> None:
    adapter = _adapter()
    assert section_key_or_raise(adapter, 0) == 1
    assert section_key_or_raise(adapter, 7) == 7


def test_section_key_missing_raises() -> None:
    transport = FixtureTransport(FIXTURES, {"GET /library/sections": "sections.json"})
    adapter = PlexAdapter("http://plex.example.test", "t", transport)
    assert section_key_or_raise(adapter, 0) == 1

    empty = FixtureTransport(FIXTURES, {})
    with pytest.raises(AdapterError):
        PlexAdapter("http://plex.example.test", "t", empty).artist_section()


def test_token_travels_in_header_only() -> None:
    seen: list[httpx.Request] = []
    payload = json.loads((FIXTURES / "sections.json").read_text())

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=payload)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = PlexAdapter(
        "http://plex.example.test:32400", "plex-token", HttpJsonTransport(client=client)
    )
    assert len(adapter.sections()) == 2
    assert seen[0].headers["X-Plex-Token"] == "plex-token"
    assert "plex-token" not in str(seen[0].url)


def test_artists_tolerate_an_empty_title() -> None:
    """A Plex artist whose metadata was never fetched has title ""; the listing must survive."""
    payload = {
        "MediaContainer": {
            "size": 2,
            "Metadata": [
                {"ratingKey": "501", "title": "", "guid": "local://501"},
                {"ratingKey": "502", "title": "Artist One", "Guid": [{"id": "mbid://x"}]},
            ],
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = PlexAdapter("http://plex.example.test:32400", "t", HttpJsonTransport(client=client))
    artists = adapter.artists(9)
    assert [(artist.rating_key, artist.name) for artist in artists] == [
        ("501", ""),
        ("502", "Artist One"),
    ]


def test_fixture_missing_raises() -> None:
    transport = FixtureTransport(FIXTURES, {"GET /library/sections": "sections.json"})
    adapter = PlexAdapter("http://plex.example.test", "t", transport)
    with pytest.raises(AdapterError) as error:
        adapter.artists(1)
    assert error.value.error_class == "fixture_missing"
