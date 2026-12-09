"""MusicBrainz adapter: url-rels parsing, the mandatory User-Agent and the 1 req/s limiter."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from vibarr.adapters.base import USER_AGENT, FixtureTransport, HttpJsonTransport
from vibarr.adapters.musicbrainz import MusicBrainzAdapter

FIXTURES = Path(__file__).parent / "fixtures" / "musicbrainz"
MBID = "00000000-0000-0000-0000-000000000004"


def _adapter() -> MusicBrainzAdapter:
    return MusicBrainzAdapter.from_fixtures(FIXTURES)


def test_youtube_relations_are_returned() -> None:
    urls = _adapter().youtube_urls(MBID)
    assert urls == (
        "https://music.youtube.com/channel/UCFIXTURE0000000000000A4",
        "https://www.youtube.com/channel/UCFIXTURE0000000000000A5",
    )


def test_user_agent_header_is_descriptive() -> None:
    seen: list[httpx.Request] = []
    payload = {"relations": []}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=payload)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = MusicBrainzAdapter(HttpJsonTransport(client=client), min_interval_s=0.0)
    assert adapter.youtube_urls(MBID) == ()
    assert seen[0].headers["User-Agent"] == USER_AGENT
    assert seen[0].headers["User-Agent"].startswith("Vibarr/")


def test_rate_limiter_enforces_one_second_between_calls() -> None:
    clock_now = [100.0]
    sleeps: list[float] = []

    def clock() -> float:
        return clock_now[0]

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock_now[0] += seconds

    transport = FixtureTransport(
        FIXTURES,
        {f"GET /ws/2/artist/{MBID}?fmt=json&inc=url-rels": "artist_url_rels.json"},
    )
    adapter = MusicBrainzAdapter(transport, min_interval_s=1.0, clock=clock, sleep=sleep)
    adapter.youtube_urls(MBID)
    adapter.youtube_urls(MBID)
    assert sleeps == [1.0]


def test_non_youtube_relations_are_ignored() -> None:
    transport = FixtureTransport(
        FIXTURES,
        {f"GET /ws/2/artist/{MBID}?fmt=json&inc=url-rels": "artist_url_rels.json"},
    )
    urls = MusicBrainzAdapter(transport, min_interval_s=0.0).youtube_urls(MBID)
    assert all("example.test" not in url for url in urls)


def test_unrecorded_lookup_fails_loudly() -> None:
    from vibarr.adapters.base import AdapterError

    adapter = MusicBrainzAdapter(FixtureTransport(FIXTURES, {}), min_interval_s=0.0)
    with pytest.raises(AdapterError) as error:
        adapter.youtube_urls(MBID)
    assert error.value.error_class == "fixture_missing"
