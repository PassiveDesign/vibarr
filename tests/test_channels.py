"""Channel normalisation, the three-step seed order, overrides and approval."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest

from vibarr import db
from vibarr.adapters.base import AdapterError, FixtureTransport
from vibarr.adapters.lidarr import LidarrLink
from vibarr.adapters.musicbrainz import MusicBrainzAdapter
from vibarr.channels import (
    ChannelHit,
    LinkResolveCache,
    ProbeResolution,
    YtDlpChannelProbe,
    add_channel,
    approve_channel,
    classify_hit,
    list_channels,
    parse_youtube_target,
    resolve_all,
    seed_artist,
    verified_channel_count,
)
from vibarr.config import Settings, load_settings
from vibarr.models import Artist

FIXTURES = Path(__file__).parent / "fixtures" / "musicbrainz"
MBID_FOUR = "00000000-0000-0000-0000-000000000004"
CID_ONE = "UCFIXTURE0000000000000A1"
CID_TWO = "UCFIXTURE0000000000000A2"
CID_FOUR = "UCFIXTURE0000000000000A4"
CID_FIVE = "UCFIXTURE0000000000000A5"
CID_SEVEN = "UCFIXTURE0000000000000A7"


def make_settings(tmp_path: Path, **overrides: str) -> Settings:
    environ = {
        "VIBARR_DB_PATH": str(tmp_path / "config" / "vibarr.db"),
        "VIBARR_MUSIC_DIR": str(tmp_path / "music"),
        "VIBARR_MUSICVIDEOS_DIR": str(tmp_path / "musicvideos"),
        "VIBARR_API_KEY": "test-api-key",
        **overrides,
    }
    return load_settings(environ)


def make_conn(settings: Settings) -> sqlite3.Connection:
    db.migrate(settings.db_path)
    return db.connect(settings.db_path)


def insert_artist(
    conn: sqlite3.Connection,
    name: str,
    *,
    mbid: str | None = None,
    lidarr_artist_id: int | None = None,
) -> Artist:
    now = "2026-01-01T00:00:00Z"
    cursor = conn.execute(
        "INSERT INTO artist (name, mbid, lidarr_artist_id, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (name, mbid, lidarr_artist_id, now, now),
    )
    return Artist(
        id=int(cursor.lastrowid or 0),
        name=name,
        mbid=mbid,
        lidarr_artist_id=lidarr_artist_id,
    )


@dataclass
class FakeProbe:
    """Deterministic stand-in for yt-dlp that always answers to completion."""

    resolved: dict[str, str]
    hits: dict[str, tuple[ChannelHit, ...]]

    def resolve(self, url: str) -> ProbeResolution:
        return ProbeResolution(self.resolved.get(url), completed=True)

    def search(self, query: str) -> tuple[ChannelHit, ...]:
        return self.hits.get(query, ())


class CountingMusicBrainz:
    """MusicBrainz seam that records calls instead of opening a socket."""

    def __init__(self, urls: tuple[str, ...]) -> None:
        self.urls = urls
        self.calls = 0

    def youtube_urls(self, mbid: str) -> tuple[str, ...]:
        self.calls += 1
        return self.urls


@pytest.mark.parametrize(
    ("url", "channel_id", "probe_url"),
    [
        (f"https://www.youtube.com/channel/{CID_ONE}", CID_ONE, None),
        (f"https://music.youtube.com/channel/{CID_ONE}", CID_ONE, None),
        (f"http://youtube.com/channel/{CID_ONE}/videos", CID_ONE, None),
        (CID_ONE, CID_ONE, None),
        (
            "https://www.youtube.com/user/LegacyName",
            None,
            "https://www.youtube.com/user/LegacyName",
        ),
        (
            "https://www.youtube.com/@HandleName",
            None,
            "https://www.youtube.com/@HandleName",
        ),
        ("https://www.youtube.com/VanityName", None, "https://www.youtube.com/VanityName"),
        ("www.youtube.com/@HandleName", None, "https://www.youtube.com/@HandleName"),
    ],
)
def test_parse_youtube_targets(url: str, channel_id: str | None, probe_url: str | None) -> None:
    target = parse_youtube_target(url)
    assert target is not None
    assert target.channel_id == channel_id
    assert target.probe_url == probe_url


@pytest.mark.parametrize(
    "url",
    [
        "https://vimeo.com/artist",
        "https://www.youtube.com/watch?v=aaaaaaaaaa1",
        "https://www.youtube.com/playlist?list=PL0000000000000000000000",
        "https://www.youtube.com/channel/not-a-channel",
        "",
    ],
)
def test_non_channel_urls_are_rejected(url: str) -> None:
    assert parse_youtube_target(url) is None


@pytest.mark.parametrize(
    ("channel_name", "expected"),
    [
        ("Artist One", "official"),
        ("Artist OneVEVO", "vevo"),
        ("Artist One - Topic", "topic"),
        ("Artist One Official", "inferred"),
        ("Someone Else", None),
    ],
)
def test_classify_hit(channel_name: str, expected: str | None) -> None:
    assert classify_hit("Artist One", channel_name) == expected


@pytest.mark.parametrize(
    ("artist_name", "channel_name"),
    [
        ("Air", "Airbag"),
        ("Air", "Airbag - Topic"),
        ("Air", "AirbagVEVO"),
        ("Flo", "Flobots"),
        ("Flo", "FlobotsVEVO"),
        ("Flo", "Flobots - Topic"),
    ],
)
def test_classify_hit_rejects_prefix_collisions(artist_name: str, channel_name: str) -> None:
    """A channel that merely shares a name prefix is another artist (plan §0.8)."""
    assert classify_hit(artist_name, channel_name) is None


@pytest.mark.parametrize(
    ("artist_name", "channel_name", "expected"),
    [
        ("Air", "Air", "official"),
        ("Air", "AirVEVO", "vevo"),
        ("Air", "Air - Topic", "topic"),
        ("AC/DC", "AC/DCVEVO", "vevo"),
        ("AC/DC", "AC/DC - Topic", "topic"),
    ],
)
def test_classify_hit_accepts_suffix_identity(
    artist_name: str, channel_name: str, expected: str
) -> None:
    assert classify_hit(artist_name, channel_name) == expected


def test_search_fallback_never_trusts_a_prefix_collision(tmp_path: Path) -> None:
    """The reviewer's live case: artist "Air" must not adopt "Airbag - Topic"."""
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    artist = insert_artist(conn, "Air")
    probe = FakeProbe(
        resolved={},
        hits={
            "Air official": (ChannelHit(channel_id=CID_SEVEN, channel_name="Airbag - Topic"),),
            "Air - Topic": (ChannelHit(channel_id=CID_SEVEN, channel_name="Airbag - Topic"),),
        },
    )
    seed_artist(settings, conn, artist, probe=probe)
    assert list_channels(conn, artist.id or 0) == ()
    assert verified_channel_count(conn, artist.id or 0) == 0


def test_seed_step_one_direct_channel(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    artist = insert_artist(conn, "Artist One", mbid=MBID_FOUR, lidarr_artist_id=1)
    result = seed_artist(
        settings,
        conn,
        artist,
        links=(LidarrLink("youtube", f"https://www.youtube.com/channel/{CID_ONE}"),),
    )
    assert result.skipped_override is False
    rows = list_channels(conn, artist.id or 0)
    assert [
        (row.channel_id, row.role, row.source, row.verified, row.approved_by) for row in rows
    ] == [(CID_ONE, "official", "lidarr_links", 1, "auto")]
    assert rows[0].url == f"https://www.youtube.com/channel/{CID_ONE}"


def test_handle_link_resolved_by_probe(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    artist = insert_artist(conn, "Artist Two", lidarr_artist_id=2)
    probe = FakeProbe(resolved={"https://www.youtube.com/@ArtistTwoOfficial": CID_TWO}, hits={})
    seed_artist(
        settings,
        conn,
        artist,
        links=(LidarrLink("youtube", "https://www.youtube.com/@ArtistTwoOfficial"),),
        probe=probe,
    )
    rows = list_channels(conn, artist.id or 0)
    assert [row.channel_id for row in rows] == [CID_TWO]
    assert rows[0].source == "lidarr_links"


def test_musicbrainz_fills_the_gap_and_is_cached(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    artist = insert_artist(conn, "Artist Four", mbid=MBID_FOUR)
    mb = MusicBrainzAdapter.from_fixtures(FIXTURES)
    seed_artist(settings, conn, artist, mb_adapter=mb)
    rows = list_channels(conn, artist.id or 0)
    assert [row.channel_id for row in rows] == [CID_FOUR, CID_FIVE]
    assert {row.source for row in rows} == {"musicbrainz"}
    assert {row.role for row in rows} == {"official"}


def test_musicbrainz_not_queried_when_lidarr_resolves(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    artist = insert_artist(conn, "Artist One", mbid=MBID_FOUR, lidarr_artist_id=1)
    mb = CountingMusicBrainz((f"https://www.youtube.com/channel/{CID_FOUR}",))
    seed_artist(
        settings,
        conn,
        artist,
        links=(LidarrLink("youtube", f"https://www.youtube.com/channel/{CID_ONE}"),),
        mb_adapter=mb,  # type: ignore[arg-type]
    )
    assert mb.calls == 0


def test_search_fallback_is_inferred_until_approved(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    artist = insert_artist(conn, "Artist Five")
    probe = FakeProbe(
        resolved={},
        hits={
            "Artist Five official": (
                ChannelHit(channel_id=CID_SEVEN, channel_name="Artist Five Official"),
            )
        },
    )
    seed_artist(settings, conn, artist, probe=probe)
    rows = list_channels(conn, artist.id or 0)
    assert len(rows) == 1
    inferred = rows[0]
    assert inferred.role == "inferred"
    assert inferred.verified == 0
    assert inferred.approved_by is None
    assert inferred.source == "search"
    assert verified_channel_count(conn, artist.id or 0) == 0

    assert approve_channel(conn, artist.id or 0, CID_SEVEN) is True
    approved = list_channels(conn, artist.id or 0)[0]
    assert approved.approved_by == "user"
    assert approved.verified == 1


def test_override_wins_and_persists(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    artist = insert_artist(conn, "Artist One", lidarr_artist_id=1)
    add_channel(
        conn,
        artist_id=artist.id or 0,
        channel_id=CID_TWO,
        role="official",
        source="override",
        verified=True,
        approved_by="user",
    )
    result = seed_artist(
        settings,
        conn,
        artist,
        links=(LidarrLink("youtube", f"https://www.youtube.com/channel/{CID_ONE}"),),
    )
    assert result.skipped_override is True
    rows = list_channels(conn, artist.id or 0)
    assert [row.channel_id for row in rows] == [CID_TWO]
    assert rows[0].source == "override"


def test_seeding_is_idempotent(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    artist = insert_artist(conn, "Artist One", lidarr_artist_id=1)
    link = (LidarrLink("youtube", f"https://www.youtube.com/channel/{CID_ONE}"),)
    seed_artist(settings, conn, artist, links=link)
    second = seed_artist(settings, conn, artist, links=link)
    assert second.added == ()
    assert len(list_channels(conn, artist.id or 0)) == 1


def test_invalid_channel_id_is_rejected(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    artist = insert_artist(conn, "Artist One")
    with pytest.raises(AdapterError) as error:
        add_channel(
            conn,
            artist_id=artist.id or 0,
            channel_id="not-a-channel",
            role="official",
            source="override",
            verified=True,
            approved_by="user",
        )
    assert error.value.error_class == "invalid_channel_id"


def test_resolution_report_counts_only_verified(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    one = insert_artist(conn, "Artist One", lidarr_artist_id=1)
    five = insert_artist(conn, "Artist Five", lidarr_artist_id=5)
    insert_artist(conn, "Artist Six", lidarr_artist_id=6)
    probe = FakeProbe(
        resolved={},
        hits={
            "Artist Five official": (
                ChannelHit(channel_id=CID_SEVEN, channel_name="Artist Five Official"),
            )
        },
    )
    report = resolve_all(
        settings,
        conn,
        links_by_artist={1: (LidarrLink("youtube", f"https://www.youtube.com/channel/{CID_ONE}"),)},
        probe=probe,
    )
    assert report.total == 3
    assert report.resolved == 1
    assert report.inferred_only == 1
    assert report.unresolved == 1
    assert report.ratio == pytest.approx(1 / 3)
    assert one.id is not None and five.id is not None


def test_channel_search_disabled_skips_step_three(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, VIBARR_CHANNEL_SEARCH="false")
    conn = make_conn(settings)
    artist = insert_artist(conn, "Artist Five")
    probe = FakeProbe(
        resolved={},
        hits={
            "Artist Five official": (
                ChannelHit(channel_id=CID_SEVEN, channel_name="Artist Five Official"),
            )
        },
    )
    seed_artist(settings, conn, artist, probe=probe)
    assert list_channels(conn, artist.id or 0) == ()


def test_musicbrainz_fixture_transport_is_offline() -> None:
    adapter = MusicBrainzAdapter(
        FixtureTransport(
            FIXTURES,
            {f"GET /ws/2/artist/{MBID_FOUR}?fmt=json&inc=url-rels": "artist_url_rels.json"},
        ),
        min_interval_s=0.0,
    )
    assert len(adapter.youtube_urls(MBID_FOUR)) == 2


class CountingProbe:
    """Probe that records every URL it was asked to resolve."""

    def __init__(self, resolved: dict[str, str]) -> None:
        self.resolved = resolved
        self.calls: list[str] = []

    def resolve(self, url: str) -> ProbeResolution:
        self.calls.append(url)
        return ProbeResolution(self.resolved.get(url), completed=True)

    def search(self, query: str) -> tuple[ChannelHit, ...]:
        return ()


def test_probe_stops_immediately_on_the_youtube_bot_wall() -> None:
    invocations: list[list[str]] = []

    def runner(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
        invocations.append(argv)
        return 1, "", "ERROR: [youtube] x: Sign in to confirm you're not a bot."

    probe = YtDlpChannelProbe(Path("/bin/true"), attempts=3, runner=runner)
    blocked = probe.resolve("https://www.youtube.com/@somebody")
    assert (blocked.channel_id, blocked.completed) == (None, False)
    assert probe.blocked is True
    assert len(invocations) == 1  # no retry, no second lookup
    assert probe.search("artist official") == ()
    assert len(invocations) == 1


def test_probe_breaker_trips_after_consecutive_timeouts() -> None:
    invocations: list[list[str]] = []

    def runner(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
        invocations.append(argv)
        return 1, "", "timeout after 20s"

    probe = YtDlpChannelProbe(
        Path("/bin/true"), attempts=1, max_consecutive_failures=2, runner=runner
    )
    first = probe.resolve("https://www.youtube.com/@one")
    assert (first.channel_id, first.completed) == (None, False)
    assert probe.resolve("https://www.youtube.com/@two").completed is False
    assert probe.blocked is True
    assert probe.resolve("https://www.youtube.com/@three").completed is False
    assert len(invocations) == 2


def test_probe_marks_exit_zero_without_a_channel_as_a_completed_miss() -> None:
    """Exit 0 and no output is a proven miss; a timeout is not (finding 2)."""

    def empty_runner(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
        return 0, "", ""

    probe = YtDlpChannelProbe(Path("/bin/true"), runner=empty_runner)
    assert probe.resolve("https://www.youtube.com/@gone") == ProbeResolution(None, True)

    def timeout_runner(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
        return 1, "", "timeout after 20s"

    timing_out = YtDlpChannelProbe(
        Path("/bin/true"), attempts=1, max_consecutive_failures=5, runner=timeout_runner
    )
    assert timing_out.resolve("https://www.youtube.com/@slow") == ProbeResolution(None, False)
    assert timing_out.blocked is False


def test_link_cache_persists_hits_and_misses(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    one = insert_artist(conn, "Artist One", lidarr_artist_id=1)
    two = insert_artist(conn, "Artist Two", lidarr_artist_id=2)
    link_one = (LidarrLink("youtube", "https://www.youtube.com/@ArtistOne"),)
    link_two = (LidarrLink("youtube", "https://www.youtube.com/@ArtistTwo"),)
    probe = CountingProbe({"https://www.youtube.com/@ArtistOne": CID_ONE})
    cache = LinkResolveCache.load(conn)
    seed_artist(settings, conn, one, links=link_one, probe=probe, link_cache=cache)
    seed_artist(settings, conn, two, links=link_two, probe=probe, link_cache=cache)
    cache.save(conn)
    assert probe.calls == [
        "https://www.youtube.com/@ArtistOne",
        "https://www.youtube.com/@ArtistTwo",
    ]

    reloaded = LinkResolveCache.load(conn)
    assert reloaded.get("https://www.youtube.com/@ArtistOne") == (True, CID_ONE)
    assert reloaded.get("https://www.youtube.com/@ArtistTwo") == (True, None)

    fresh_probe = CountingProbe({})
    seed_artist(settings, conn, one, links=link_one, probe=fresh_probe, link_cache=reloaded)
    assert fresh_probe.calls == []


class FlakyProbe:
    """Probe that returns scripted outcomes in order and records every call."""

    def __init__(self, outcomes: list[ProbeResolution]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[str] = []

    def resolve(self, url: str) -> ProbeResolution:
        self.calls.append(url)
        if self._outcomes:
            return self._outcomes.pop(0)
        return ProbeResolution(None, completed=False)

    def search(self, query: str) -> tuple[ChannelHit, ...]:
        return ()


def test_transient_probe_failure_is_uncached_and_retried_next_run(tmp_path: Path) -> None:
    """A timeout is not a resolution: the next run must probe the link again."""
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    artist = insert_artist(conn, "Artist One", lidarr_artist_id=1)
    link = (LidarrLink("youtube", "https://www.youtube.com/@ArtistOne"),)
    first = FlakyProbe([ProbeResolution(None, completed=False)])
    cache = LinkResolveCache.load(conn)
    seed_artist(settings, conn, artist, links=link, probe=first, link_cache=cache)
    cache.save(conn)

    assert first.calls == ["https://www.youtube.com/@ArtistOne"]
    assert list_channels(conn, artist.id or 0) == ()
    reloaded = LinkResolveCache.load(conn)
    assert reloaded.get("https://www.youtube.com/@ArtistOne") == (False, None)

    second = FlakyProbe([ProbeResolution(CID_ONE, completed=True)])
    seed_artist(settings, conn, artist, links=link, probe=second, link_cache=reloaded)
    assert second.calls == ["https://www.youtube.com/@ArtistOne"]
    assert [row.channel_id for row in list_channels(conn, artist.id or 0)] == [CID_ONE]
