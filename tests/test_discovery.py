"""Discovery end-to-end, offline: sources → dedupe → median → score → candidate/video rows."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from vibarr import db, discovery, download, scoring
from vibarr.adapters.imvdb import ImvdbAdapter
from vibarr.adapters.ytmusic import YtMusicAdapter
from vibarr.api import routes_videos
from vibarr.config import Settings

FIXTURES = Path(__file__).parent / "fixtures"
CHANNEL = "UCFIXTURE0000000000000A1"
NOW = "2026-12-10T00:00:00Z"

IMVDB_ROUTES = {
    "GET /api/v1/entity/1?include=artist_videos": "entity_1.json",
    "GET /api/v1/video/10?include=sources": "video_10.json",
    "GET /api/v1/video/11?include=sources": "video_11.json",
    "GET /api/v1/video/12?include=sources": "video_12.json",
}


class FakeYTMusic:
    """Fixture replay for the two ytmusicapi calls."""

    def __init__(self, *, fail: bool = False) -> None:
        self._fail = fail

    def _document(self, name: str) -> Mapping[str, object]:
        return json.loads((FIXTURES / "ytmusic" / name).read_text(encoding="utf-8"))

    def get_artist(self, channel_id: str) -> Mapping[str, object]:
        del channel_id
        if self._fail:
            raise RuntimeError("invented upstream failure")
        return self._document("artist_shelf.json")

    def get_playlist(self, playlist_id: str, limit: int | None = None) -> Mapping[str, object]:
        del playlist_id, limit
        if self._fail:
            raise RuntimeError("invented upstream failure")
        return self._document("videos_playlist.json")


def scripted_enumerator(
    *,
    videos_output: str = (
        "aaaaaaaaaa2|Artist One - Song Two (Official Music Video)|5000|203\n"
        "aaaaaaaaaa6|Artist One - Song Six (Live at Wembley)|5000|300\n"
    ),
    videos_code: int = 0,
    videos_stderr: str = "",
    playlists_output: str = "",
    playlist_output: str = "",
    search_output: str = ("aaaaaaaaaa7|Artist One - Song Three (Official Video)|700000|245\n"),
) -> tuple[discovery.ChannelEnumerator, list[list[str]]]:
    calls: list[list[str]] = []

    def runner(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
        del timeout_s
        calls.append(argv)
        target = argv[-1]
        if target.endswith("/videos"):
            return videos_code, videos_output, videos_stderr
        if target.endswith("/playlists"):
            return 0, playlists_output, ""
        if "list=" in target:
            return 0, playlist_output, ""
        if "ytsearch" in target:
            return 0, search_output, ""
        return 1, "", "unexpected target"

    enumerator = discovery.ChannelEnumerator(
        Path("/fixtures/bin/yt-dlp"), attempts=1, runner=runner
    )
    return enumerator, calls


def make_settings(tmp_path: Path, **overrides: str) -> Settings:
    from vibarr.config import load_settings

    return load_settings(
        {
            "VIBARR_DB_PATH": str(tmp_path / "config" / "vibarr.db"),
            "VIBARR_MUSIC_DIR": "/music",
            "VIBARR_MUSICVIDEOS_DIR": str(tmp_path / "musicvideos"),
            "VIBARR_API_KEY": "test-api-key",
            # This suite describes discovery without the track-match rule (VIBARR-17).
            "VIBARR_REQUIRE_TRACK_MATCH": "false",
            **overrides,
        }
    )


def make_conn(settings: Settings) -> sqlite3.Connection:
    db.migrate(settings.db_path)
    return db.connect(settings.db_path)


def seed_artist(
    conn: sqlite3.Connection,
    *,
    artist_id: int = 1,
    name: str = "Artist One",
    mbid: str | None = None,
    backfill_depth: int | None = None,
    enabled: int = 1,
) -> None:
    conn.execute(
        "INSERT INTO artist (id, mbid, name, enabled, has_track_files, backfill_depth, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, 1, ?, ?, ?)",
        (artist_id, mbid, name, enabled, backfill_depth, NOW, NOW),
    )


def seed_channel(
    conn: sqlite3.Connection,
    artist_id: int = 1,
    channel_id: str = CHANNEL,
    role: str = "official",
    approved_by: str | None = "auto",
) -> None:
    conn.execute(
        "INSERT INTO artist_channel (artist_id, channel_id, url, role, verified, source, "
        "approved_by, added_at) VALUES (?, ?, ?, ?, 1, 'lidarr_links', ?, ?)",
        (
            artist_id,
            channel_id,
            f"https://example.test/channel/{channel_id}",
            role,
            approved_by,
            NOW,
        ),
    )


def seed_track(
    conn: sqlite3.Connection,
    track_id: int,
    artist_id: int,
    title: str,
    *,
    album: str = "Album One",
    year: int = 2010,
    duration_s: int = 214,
) -> None:
    conn.execute(
        "INSERT INTO track_ref (id, artist_id, title, title_variants, album_title, album_year, "
        "duration_ms, filename, path, created_at, updated_at) "
        "VALUES (?, ?, ?, '[]', ?, ?, ?, ?, ?, ?, ?)",
        (
            track_id,
            artist_id,
            title,
            album,
            year,
            duration_s * 1000,
            f"Artist One - {album} - 01 - {title}.flac",
            f"/music/Artist One/{album}/{title}.flac",
            NOW,
            NOW,
        ),
    )


def candidates(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {
        str(row["video_id"]): row
        for row in conn.execute("SELECT * FROM candidate ORDER BY video_id").fetchall()
    }


def videos(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {
        str(row["video_id"]): row
        for row in conn.execute("SELECT * FROM video ORDER BY video_id").fetchall()
    }


class FakeProber:
    """Scripted oEmbed prober: records calls and returns per-video titles (or fails)."""

    def __init__(
        self, titles: Mapping[str, str | None] | None = None, *, fail: bool = False
    ) -> None:
        self._titles = dict(titles or {})
        self._fail = fail
        self.calls: list[str] = []

    def probe_title(self, video_id: str) -> str | None:
        self.calls.append(video_id)
        if self._fail:
            return None
        return self._titles.get(video_id)


class PlainTitlesYTMusic:
    """Fixture replay whose auto-band upload titles carry no marker (plain titles)."""

    def get_artist(self, channel_id: str) -> Mapping[str, object]:
        del channel_id
        return json.loads((FIXTURES / "ytmusic" / "artist_shelf.json").read_text(encoding="utf-8"))

    def get_playlist(self, playlist_id: str, limit: int | None = None) -> Mapping[str, object]:
        del playlist_id, limit
        document = json.loads(
            (FIXTURES / "ytmusic" / "videos_playlist.json").read_text(encoding="utf-8")
        )
        plain = {"aaaaaaaaaa1": "Artist One - Song One", "aaaaaaaaaa2": "Artist One - Song Two"}
        for track in document["tracks"]:
            if track["videoId"] in plain:
                track["title"] = plain[track["videoId"]]
        return document


def _build_seeded(base: Path, **overrides: str) -> tuple[sqlite3.Connection, Settings]:
    settings = make_settings(base, **overrides)
    conn = make_conn(settings)
    seed_artist(conn, backfill_depth=10)
    seed_channel(conn)
    seed_track(conn, 101, 1, "Song One")
    seed_track(conn, 102, 1, "Song Two", duration_s=198)
    seed_track(conn, 103, 1, "Song Three", duration_s=245)
    conn.commit()
    return conn, settings


@pytest.fixture
def seeded(tmp_path: Path) -> tuple[sqlite3.Connection, Settings]:
    conn, settings = _build_seeded(tmp_path)
    yield conn, settings
    conn.close()


def test_full_pipeline_stores_candidates_videos_and_rejections(
    seeded: tuple[sqlite3.Connection, Settings],
) -> None:
    conn, settings = seeded
    enumerator, calls = scripted_enumerator()
    sources = discovery.DiscoverySources(
        ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1),
        enumerator=enumerator,
    )
    report = discovery.discover_artist(settings, conn, 1, sources=sources)

    rows = candidates(conn)
    assert set(rows) == {"aaaaaaaaaa1", "aaaaaaaaaa2", "aaaaaaaaaa5", "aaaaaaaaaa6", "aaaaaaaaaa7"}
    # OMV shelf wins the dedupe against the channel enumeration for aaaaaaaaaa2
    assert str(rows["aaaaaaaaaa2"]["source"]) == "ytmusic_omv"
    assert int(rows["aaaaaaaaaa2"]["views"]) == 2_400_000_000
    assert str(rows["aaaaaaaaaa1"]["status"]) == "auto"
    assert int(rows["aaaaaaaaaa1"]["score"]) == 95
    # search-sourced rows never leave the review queue
    assert str(rows["aaaaaaaaaa7"]["source"]) == "search"
    assert str(rows["aaaaaaaaaa7"]["status"]) == "pending"
    assert rows["aaaaaaaaaa7"]["decided_by"] is None
    # an official but trackless video stays unlinked rather than guessing a track
    assert rows["aaaaaaaaaa5"]["track_ref_id"] is None
    assert str(rows["aaaaaaaaaa5"]["song_title"]) == "Song Five"
    assert rows["aaaaaaaaaa1"]["track_ref_id"] == 101
    assert int(rows["aaaaaaaaaa6"]["score"]) < 50
    assert str(rows["aaaaaaaaaa6"]["status"]) == "rejected"

    stored = videos(conn)
    assert set(stored) == set(rows)
    assert str(stored["aaaaaaaaaa1"]["status"]) == "discovered"
    assert str(stored["aaaaaaaaaa1"]["decision"]) == "auto"
    assert str(stored["aaaaaaaaaa6"]["status"]) == "rejected"
    assert float(stored["aaaaaaaaaa1"]["match_confidence"]) == pytest.approx(0.6)

    # every rejection is an event carrying the score and the signals
    rejections = conn.execute(
        "SELECT payload_json FROM event WHERE kind = 'candidate_rejected'"
    ).fetchall()
    assert len(rejections) == 1
    payload = json.loads(str(rejections[0]["payload_json"]))
    assert payload["score"] == int(rows["aaaaaaaaaa6"]["score"])
    assert payload["signals"]["version"] == scoring.SIGNALS_VERSION

    # the median is over the whole artist batch and stored in every row
    views = [row["views"] for row in rows.values()]
    assert report.artist_id == 1
    for row in rows.values():
        signals = json.loads(str(row["signals_json"]))
        assert signals["views"]["artist_median"] == scoring.artist_median_views(views)
    assert report.auto == 2
    assert report.pending == 2
    assert report.rejected == 1
    assert report.errors == ()
    assert any("ytsearch" in call[-1] for call in calls)


def test_backfill_depth_caps_the_channel_enumeration(
    seeded: tuple[sqlite3.Connection, Settings],
) -> None:
    conn, settings = seeded
    enumerator, calls = scripted_enumerator()
    sources = discovery.DiscoverySources(enumerator=enumerator)
    discovery.discover_artist(settings, conn, 1, sources=sources)
    videos_call = next(call for call in calls if call[-1].endswith("/videos"))
    assert videos_call[videos_call.index("--playlist-end") + 1] == "10"


def test_playlist_fallback_when_the_channel_has_no_videos_tab(
    seeded: tuple[sqlite3.Connection, Settings],
) -> None:
    conn, settings = seeded
    enumerator, _calls = scripted_enumerator(
        videos_code=1,
        videos_stderr="ERROR: [youtube:tab] UCFIXTURE0000000000000A1: This channel does not "
        "have a videos tab",
        playlists_output="PLFIXTUREVIDEOS|Artist One Videos\nPLFIXTURELYRICS|Lyric Videos\n",
        playlist_output="aaaaaaaaaa8|Artist One - Song Two (Official Music Video)|4000|199\n",
    )
    sources = discovery.DiscoverySources(enumerator=enumerator)
    discovery.discover_artist(settings, conn, 1, sources=sources)
    assert "aaaaaaaaaa8" in candidates(conn)


def test_imvdb_rows_are_scored_only_when_the_source_is_configured(
    seeded: tuple[sqlite3.Connection, Settings],
) -> None:
    conn, settings = seeded
    imvdb = ImvdbAdapter.from_fixtures(FIXTURES / "imvdb", IMVDB_ROUTES)
    sources = discovery.DiscoverySources(
        imvdb=imvdb, imvdb_entities={"00000000-0000-0000-0000-000000000001": 1}
    )
    conn.execute("UPDATE artist SET mbid = '00000000-0000-0000-0000-000000000001' WHERE id = 1")
    discovery.discover_artist(settings, conn, 1, sources=sources)
    rows = candidates(conn)
    assert rows["aaaaaaaaaa1"]["source"] == "imvdb"
    signals = json.loads(str(rows["aaaaaaaaaa1"]["signals_json"]))
    assert signals["source_match"] == {"matched": True, "via": "imvdb", "points": 40}
    # the non-primary youtube source is not a candidate
    assert "aaaaaaaaaa9" not in rows


def test_a_failing_source_is_recorded_and_does_not_stop_the_artist(
    seeded: tuple[sqlite3.Connection, Settings],
) -> None:
    conn, settings = seeded
    enumerator, _calls = scripted_enumerator()
    sources = discovery.DiscoverySources(
        ytmusic=YtMusicAdapter(FakeYTMusic(fail=True), attempts=1),
        enumerator=enumerator,
    )
    report = discovery.discover_artist(settings, conn, 1, sources=sources)
    assert report.errors
    assert report.errors[0].startswith("ytmusic ")
    assert "transport" in report.errors[0]
    assert "aaaaaaaaaa6" in candidates(conn)


def test_re_running_preserves_a_user_decision(
    seeded: tuple[sqlite3.Connection, Settings],
) -> None:
    conn, settings = seeded
    sources = discovery.DiscoverySources(
        ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1),
        enumerator=scripted_enumerator()[0],
    )
    discovery.discover_artist(settings, conn, 1, sources=sources)
    conn.execute(
        "UPDATE candidate SET status = 'approved', decided_by = 'user' "
        "WHERE video_id = 'aaaaaaaaaa1'"
    )
    conn.commit()
    report = discovery.discover_artist(settings, conn, 1, sources=sources)
    row = candidates(conn)["aaaaaaaaaa1"]
    assert row["status"] == "approved"
    assert row["decided_by"] == "user"
    assert report.unchanged >= 1
    # the video row keeps the human decision too
    assert str(videos(conn)["aaaaaaaaaa1"]["decision"]) == "auto"
    conn.execute("UPDATE video SET decision = 'approved' WHERE video_id = 'aaaaaaaaaa1'")
    conn.commit()
    discovery.discover_artist(settings, conn, 1, sources=sources)
    assert str(videos(conn)["aaaaaaaaaa1"]["decision"]) == "approved"


def test_rediscovers_preserves_an_unlinked_video(
    seeded: tuple[sqlite3.Connection, Settings],
) -> None:
    conn, settings = seeded
    sources = discovery.DiscoverySources(
        ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1),
        enumerator=scripted_enumerator()[0],
    )
    discovery.discover_artist(settings, conn, 1, sources=sources)
    conn.execute(
        "UPDATE video SET status = 'unlinked', decision = 'auto', path = '/musicvideos/a.mp4' "
        "WHERE video_id = 'aaaaaaaaaa1'"
    )
    conn.execute("UPDATE candidate SET score = 1 WHERE video_id = 'aaaaaaaaaa1'")
    conn.commit()
    discovery.discover_artist(settings, conn, 1, sources=sources)
    video = videos(conn)["aaaaaaaaaa1"]
    assert str(video["status"]) == "unlinked"
    assert str(video["decision"]) == "auto"
    assert str(video["path"]) == "/musicvideos/a.mp4"
    # the candidate row is still refreshed by the re-scan
    assert int(candidates(conn)["aaaaaaaaaa1"]["score"]) == 95


def test_eligible_artist_ids_require_tracks_and_a_non_topic_channel(
    seeded: tuple[sqlite3.Connection, Settings],
) -> None:
    conn, _settings = seeded
    seed_artist(conn, artist_id=2, name="Artist Two")
    seed_channel(conn, 2, "UCFIXTURE0000000000000B2", role="topic")
    seed_track(conn, 201, 2, "Song Two")
    seed_artist(conn, artist_id=3, name="Artist Three")
    seed_channel(conn, 3, "UCFIXTURE0000000000000C3")
    conn.commit()
    assert discovery.eligible_artist_ids(conn) == (1,)


def test_discover_artists_aggregates_and_isolates_failures(
    seeded: tuple[sqlite3.Connection, Settings],
) -> None:
    conn, settings = seeded
    sources = discovery.DiscoverySources(
        ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1),
        enumerator=scripted_enumerator()[0],
    )
    report = discovery.discover_artists(settings, conn, [1, 999], sources=sources)
    assert [item.artist_id for item in report.artists] == [1, 999]
    payload = report.as_dict()
    assert payload["artists"] == 2
    assert payload["auto"] == 2
    assert payload["errors"] == 1


def test_unknown_artist_is_an_error_not_a_silent_no_op(
    seeded: tuple[sqlite3.Connection, Settings],
) -> None:
    conn, settings = seeded
    with pytest.raises(ValueError):
        discovery.discover_artist(settings, conn, 404, sources=discovery.DiscoverySources())


def test_parse_enumerated_tolerates_missing_fields() -> None:
    rows = discovery.parse_enumerated(
        "aaaaaaaaaa1|Artist One - Song One|1234|212\n"
        "aaaaaaaaaa2|Artist One - Song Two|NA|NA\n"
        "not-enough-fields\n"
    )
    assert [(row.video_id, row.views, row.duration_s) for row in rows] == [
        ("aaaaaaaaaa1", 1234, 212),
        ("aaaaaaaaaa2", None, None),
    ]


def test_a_missing_tab_is_not_a_failure_and_does_not_disable_the_enumerator() -> None:
    enumerator, _calls = scripted_enumerator(
        videos_code=1,
        videos_stderr="ERROR: [youtube:tab] UCFIXTURE0000000000000A1: This channel does not "
        "have a videos tab",
    )
    assert enumerator.channel_videos(CHANNEL, 5) == ()
    assert not enumerator.blocked


def test_repeated_transport_failures_disable_the_enumerator() -> None:
    def runner(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
        del argv, timeout_s
        return 1, "", "ERROR: unable to download: network unreachable"

    enumerator = discovery.ChannelEnumerator(
        Path("/fixtures/bin/yt-dlp"), attempts=1, max_consecutive_failures=2, runner=runner
    )
    enumerator.channel_videos(CHANNEL, 5)
    assert enumerator.blocked


def test_a_rescan_re_scores_an_automatically_rejected_row(
    seeded: tuple[sqlite3.Connection, Settings],
) -> None:
    conn, settings = seeded
    sources = discovery.DiscoverySources(
        ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1),
        enumerator=scripted_enumerator()[0],
    )
    discovery.discover_artist(settings, conn, 1, sources=sources)
    rejected = conn.execute("SELECT video_id FROM candidate WHERE status = 'rejected'").fetchall()
    assert rejected
    video_id = str(rejected[0]["video_id"])
    before = int(candidates(conn)[video_id]["score"])
    # an automatic rejection is not a human decision: re-scoring under new weights changes it
    relaxed = settings.model_copy(update={"score_keyword_penalty": 0})
    discovery.discover_artist(relaxed, conn, 1, sources=sources)
    row = candidates(conn)[video_id]
    assert int(row["score"]) > before
    assert row["status"] == "rejected"


def test_a_rescan_does_not_duplicate_rejection_events(
    seeded: tuple[sqlite3.Connection, Settings],
) -> None:
    conn, settings = seeded
    sources = discovery.DiscoverySources(
        ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1),
        enumerator=scripted_enumerator()[0],
    )
    discovery.discover_artist(settings, conn, 1, sources=sources)
    rejected = int(
        conn.execute("SELECT COUNT(*) FROM candidate WHERE status = 'rejected'").fetchone()[0]
    )
    discovery.discover_artist(settings, conn, 1, sources=sources)
    events = int(
        conn.execute("SELECT COUNT(*) FROM event WHERE kind = 'candidate_rejected'").fetchone()[0]
    )
    assert rejected == events == 1


def test_rediscovers_preserves_failed_and_ignored(
    seeded: tuple[sqlite3.Connection, Settings],
) -> None:
    conn, settings = seeded
    sources = discovery.DiscoverySources(
        ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1),
        enumerator=scripted_enumerator()[0],
    )
    discovery.discover_artist(settings, conn, 1, sources=sources)
    conn.execute(
        "UPDATE video SET status = 'failed', decision = 'auto', error_class = 'removed', "
        "error_message = 'Video unavailable', failed_at = ?, failure_count = 2 "
        "WHERE video_id = 'aaaaaaaaaa1'",
        (NOW,),
    )
    conn.execute("UPDATE candidate SET score = 1 WHERE video_id = 'aaaaaaaaaa1'")
    conn.commit()
    discovery.discover_artist(settings, conn, 1, sources=sources)
    failed = videos(conn)["aaaaaaaaaa1"]
    assert str(failed["status"]) == "failed"
    assert str(failed["decision"]) == "auto"
    assert str(failed["error_class"]) == "removed"
    assert str(failed["error_message"]) == "Video unavailable"
    assert str(failed["failed_at"]) == NOW
    assert int(failed["failure_count"]) == 2
    assert int(candidates(conn)["aaaaaaaaaa1"]["score"]) == 95

    conn.execute(
        "UPDATE video SET status = 'ignored', ignored_at = ?, error_class = 'removed' "
        "WHERE video_id = 'aaaaaaaaaa1'",
        (NOW,),
    )
    conn.execute("UPDATE candidate SET score = 1 WHERE video_id = 'aaaaaaaaaa1'")
    conn.commit()
    discovery.discover_artist(settings, conn, 1, sources=sources)
    ignored = videos(conn)["aaaaaaaaaa1"]
    assert str(ignored["status"]) == "ignored"
    assert str(ignored["ignored_at"]) == NOW
    assert str(ignored["error_class"]) == "removed"
    assert int(candidates(conn)["aaaaaaaaaa1"]["score"]) == 95


def _official_prober() -> FakeProber:
    return FakeProber(
        {
            "aaaaaaaaaa1": "Artist One - Song One (Official Music Video)",
            "aaaaaaaaaa2": "Artist One - Song Two (Official Music Video)",
        }
    )


def test_official_probe_title_auto_accepts_and_stores_the_probe(
    seeded: tuple[sqlite3.Connection, Settings],
) -> None:
    conn, settings = seeded
    prober = _official_prober()
    sources = discovery.DiscoverySources(
        ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1),
        enumerator=scripted_enumerator()[0],
        prober=prober,
    )
    report = discovery.discover_artist(settings, conn, 1, sources=sources)
    row = videos(conn)["aaaaaaaaaa1"]
    assert str(row["decision"]) == "auto"
    assert str(row["content_class"]) == "official_music_video"
    assert str(row["content_class_source"]) == "probe"
    assert str(row["probed_title"]) == "Artist One - Song One (Official Music Video)"
    assert row["probed_at"] is not None
    assert str(candidates(conn)["aaaaaaaaaa1"]["status"]) == "auto"
    assert report.auto == 2
    signals = json.loads(str(row["signals_json"]))
    assert signals["content_class"] == "official_music_video"


def test_probed_non_video_and_unmarked_titles_are_held_pending(tmp_path: Path) -> None:
    cases = (
        ("(Official Audio)", "official_audio"),
        ("(Official Lyric Video)", "official_lyric"),
        ("(Visualizer)", "official_visualizer"),
        ("(Official Live Video)", "live"),
        ("", "unmarked"),
    )
    for index, (suffix, expected) in enumerate(cases):
        base = tmp_path / f"case-{index}"
        base.mkdir()
        conn, settings = _build_seeded(base)
        try:
            prober = FakeProber(
                {
                    "aaaaaaaaaa1": f"Artist One - Song One {suffix}".strip(),
                    "aaaaaaaaaa2": f"Artist One - Song Two {suffix}".strip(),
                }
            )
            sources = discovery.DiscoverySources(
                ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1),
                enumerator=scripted_enumerator()[0],
                prober=prober,
            )
            report = discovery.discover_artist(settings, conn, 1, sources=sources)
            row = videos(conn)["aaaaaaaaaa1"]
            assert row["decision"] is None, suffix
            assert str(row["status"]) == "discovered", suffix
            assert str(row["content_class"]) == expected, suffix
            assert str(row["content_class_source"]) == "probe", suffix
            candidate = candidates(conn)["aaaaaaaaaa1"]
            assert str(candidate["status"]) == "pending", suffix
            assert candidate["decided_by"] is None, suffix
            held = conn.execute(
                "SELECT COUNT(*) FROM event WHERE kind = 'candidate_held' "
                "AND video_id = 'aaaaaaaaaa1'"
            ).fetchone()
            assert int(held[0]) == 1, suffix
            assert report.auto == 0, suffix
        finally:
            conn.close()


def test_probe_failure_falls_back_to_the_stored_title(tmp_path: Path) -> None:
    official_base = tmp_path / "official"
    official_base.mkdir()
    conn, settings = _build_seeded(official_base)
    try:
        sources = discovery.DiscoverySources(
            ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1),
            enumerator=scripted_enumerator()[0],
            prober=FakeProber(fail=True),
        )
        report = discovery.discover_artist(settings, conn, 1, sources=sources)
        row = videos(conn)["aaaaaaaaaa1"]
        assert str(row["decision"]) == "auto"
        assert str(row["content_class"]) == "official_music_video"
        assert str(row["content_class_source"]) == "title"
        assert row["probed_title"] is None
        assert row["probed_at"] is not None
        assert report.auto == 2
    finally:
        conn.close()

    plain_base = tmp_path / "plain"
    plain_base.mkdir()
    plain_conn, plain_settings = _build_seeded(plain_base)
    try:
        sources = discovery.DiscoverySources(
            ytmusic=YtMusicAdapter(PlainTitlesYTMusic(), attempts=1),
            enumerator=scripted_enumerator()[0],
            prober=FakeProber(fail=True),
        )
        report = discovery.discover_artist(plain_settings, plain_conn, 1, sources=sources)
        row = videos(plain_conn)["aaaaaaaaaa1"]
        assert row["decision"] is None
        assert str(row["content_class"]) == "unmarked"
        assert str(row["content_class_source"]) == "title"
        assert row["probed_title"] is None
        assert row["probed_at"] is not None
        assert report.auto == 0
    finally:
        plain_conn.close()


def test_probe_is_skipped_for_the_review_band_and_when_probing_is_disabled(
    seeded: tuple[sqlite3.Connection, Settings], tmp_path: Path
) -> None:
    conn, settings = seeded
    prober = FakeProber({"aaaaaaaaaa7": "Artist One - Song Three (Official Music Video)"})
    sources = discovery.DiscoverySources(enumerator=scripted_enumerator()[0], prober=prober)
    discovery.discover_artist(settings, conn, 1, sources=sources)
    assert prober.calls == []
    assert str(candidates(conn)["aaaaaaaaaa7"]["source"]) == "search"
    assert videos(conn)["aaaaaaaaaa7"]["probed_at"] is None
    assert videos(conn)["aaaaaaaaaa2"]["probed_at"] is None

    disabled_base = tmp_path / "disabled"
    disabled_base.mkdir()
    d_conn, disabled = _build_seeded(disabled_base, VIBARR_PROBE_TITLES="false")
    try:
        disabled_prober = _official_prober()
        sources = discovery.DiscoverySources(
            ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1),
            enumerator=scripted_enumerator()[0],
            prober=disabled_prober,
        )
        discovery.discover_artist(disabled, d_conn, 1, sources=sources)
        assert disabled_prober.calls == []
        official_row = videos(d_conn)["aaaaaaaaaa1"]
        assert str(official_row["decision"]) == "auto"
        assert str(official_row["content_class_source"]) == "title"
        assert official_row["probed_at"] is None
    finally:
        d_conn.close()

    plain_base = tmp_path / "disabled-plain"
    plain_base.mkdir()
    p_conn, plain_disabled = _build_seeded(plain_base, VIBARR_PROBE_TITLES="false")
    try:
        plain_prober = _official_prober()
        sources = discovery.DiscoverySources(
            ytmusic=YtMusicAdapter(PlainTitlesYTMusic(), attempts=1),
            enumerator=scripted_enumerator()[0],
            prober=plain_prober,
        )
        discovery.discover_artist(plain_disabled, p_conn, 1, sources=sources)
        assert plain_prober.calls == []
        plain_row = videos(p_conn)["aaaaaaaaaa1"]
        assert plain_row["decision"] is None
        assert str(plain_row["content_class"]) == "unmarked"
        assert plain_row["probed_at"] is None
    finally:
        p_conn.close()


def test_a_cached_probe_is_reused_by_a_second_discovery_run(
    seeded: tuple[sqlite3.Connection, Settings], tmp_path: Path
) -> None:
    conn, settings = seeded
    prober = _official_prober()
    sources = discovery.DiscoverySources(
        ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1),
        enumerator=scripted_enumerator()[0],
        prober=prober,
    )
    discovery.discover_artist(settings, conn, 1, sources=sources)
    first_calls = sorted(prober.calls)
    assert first_calls == ["aaaaaaaaaa1", "aaaaaaaaaa2"]
    before = {
        video_id: (str(row["decision"]), str(row["content_class"]), row["probed_title"])
        for video_id, row in videos(conn).items()
    }
    discovery.discover_artist(settings, conn, 1, sources=sources)
    assert sorted(prober.calls) == first_calls
    assert len(prober.calls) == 2
    after = {
        video_id: (str(row["decision"]), str(row["content_class"]), row["probed_title"])
        for video_id, row in videos(conn).items()
    }
    assert after == before

    failure_base = tmp_path / "cached-failure"
    failure_base.mkdir()
    f_conn, f_settings = _build_seeded(failure_base)
    try:
        f_prober = FakeProber(fail=True)
        sources = discovery.DiscoverySources(
            ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1),
            enumerator=scripted_enumerator()[0],
            prober=f_prober,
        )
        discovery.discover_artist(f_settings, f_conn, 1, sources=sources)
        assert len(f_prober.calls) == 2
        discovery.discover_artist(f_settings, f_conn, 1, sources=sources)
        assert len(f_prober.calls) == 2
        row = videos(f_conn)["aaaaaaaaaa1"]
        assert row["probed_title"] is None
        assert row["probed_at"] is not None
        assert str(row["decision"]) == "auto"
    finally:
        f_conn.close()


def test_content_types_opt_in_lets_a_lyric_candidate_auto_accept_as_lyrics(
    seeded: tuple[sqlite3.Connection, Settings],
) -> None:
    conn, settings = seeded
    conn.execute(
        "UPDATE artist SET content_types = ? WHERE id = 1",
        (
            '{"music_video":true,"live":false,"lyrics":true,"concert":false,'
            '"interview":false,"behind_the_scenes":false}',
        ),
    )
    conn.commit()
    prober = FakeProber(
        {
            "aaaaaaaaaa1": "Artist One - Song One (Official Lyric Video)",
            "aaaaaaaaaa2": "Artist One - Song Two (Official Lyric Video)",
        }
    )
    sources = discovery.DiscoverySources(
        ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1),
        enumerator=scripted_enumerator()[0],
        prober=prober,
    )
    report = discovery.discover_artist(settings, conn, 1, sources=sources)
    row = videos(conn)["aaaaaaaaaa1"]
    assert str(row["decision"]) == "auto"
    assert str(row["content_type"]) == "lyrics"
    assert str(row["content_class"]) == "official_lyric"
    assert report.auto == 2


def test_signals_carry_the_content_class_and_shape_version_2(
    seeded: tuple[sqlite3.Connection, Settings],
) -> None:
    from test_scoring import SIGNAL_KEYS

    conn, settings = seeded
    prober = _official_prober()
    sources = discovery.DiscoverySources(
        ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1),
        enumerator=scripted_enumerator()[0],
        prober=prober,
    )
    discovery.discover_artist(settings, conn, 1, sources=sources)
    signals = json.loads(str(videos(conn)["aaaaaaaaaa1"]["signals_json"]))
    assert signals["version"] == 2
    assert signals["content_class"] == "official_music_video"
    assert set(signals) == SIGNAL_KEYS


def test_rescreening_never_overrides_an_approved_or_rejected_human_decision(
    seeded: tuple[sqlite3.Connection, Settings],
) -> None:
    conn, settings = seeded
    sources = discovery.DiscoverySources(
        ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1),
        enumerator=scripted_enumerator()[0],
        prober=_official_prober(),
    )
    discovery.discover_artist(settings, conn, 1, sources=sources)
    conn.execute(
        "UPDATE candidate SET status = 'approved', decided_by = 'user' "
        "WHERE video_id = 'aaaaaaaaaa1'"
    )
    conn.execute("UPDATE video SET decision = 'approved' WHERE video_id = 'aaaaaaaaaa1'")
    conn.execute(
        "UPDATE candidate SET status = 'rejected', decided_by = 'user' "
        "WHERE video_id = 'aaaaaaaaaa6'"
    )
    conn.execute("UPDATE video SET decision = 'rejected' WHERE video_id = 'aaaaaaaaaa6'")
    conn.execute(
        "UPDATE video SET probed_title = NULL, probed_at = NULL WHERE video_id = 'aaaaaaaaaa2'"
    )
    conn.commit()
    rescreening = discovery.DiscoverySources(
        ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1),
        enumerator=scripted_enumerator()[0],
        prober=FakeProber(
            {
                "aaaaaaaaaa1": "Artist One - Song One (Official Audio)",
                "aaaaaaaaaa2": "Artist One - Song Two (Official Audio)",
            }
        ),
    )
    report = discovery.discover_artist(settings, conn, 1, sources=rescreening)
    approved_candidate = candidates(conn)["aaaaaaaaaa1"]
    assert str(approved_candidate["status"]) == "approved"
    assert str(approved_candidate["decided_by"]) == "user"
    approved_video = videos(conn)["aaaaaaaaaa1"]
    assert str(approved_video["decision"]) == "approved"
    assert str(approved_video["content_class"]) == "official_music_video"
    rejected_candidate = candidates(conn)["aaaaaaaaaa6"]
    assert str(rejected_candidate["status"]) == "rejected"
    assert str(rejected_candidate["decided_by"]) == "user"
    assert str(videos(conn)["aaaaaaaaaa6"]["decision"]) == "rejected"
    assert videos(conn)["aaaaaaaaaa2"]["decision"] is None
    assert report.unchanged >= 2


def _seed_second_artist(conn: sqlite3.Connection) -> None:
    """A second artist on the same channel, with its own track for the shared video."""
    seed_artist(conn, artist_id=2, name="Artist Two")
    seed_channel(conn, 2)
    seed_track(conn, 201, 2, "Song One")
    conn.commit()


@pytest.mark.parametrize(
    ("decide", "decision"),
    [
        pytest.param(routes_videos.approve_video, "approved", id="approve"),
        pytest.param(routes_videos.reject_video, "rejected", id="reject"),
    ],
)
def test_a_second_artist_never_overwrites_a_human_decision(
    seeded: tuple[sqlite3.Connection, Settings],
    decide: Callable[..., dict[str, object]],
    decision: str,
) -> None:
    conn, settings = seeded
    sources = discovery.DiscoverySources(ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1))
    discovery.discover_artist(settings, conn, 1, sources=sources)
    decide(conn, "aaaaaaaaaa1")
    decided = dict(videos(conn)["aaaaaaaaaa1"])
    assert (decided["artist_id"], decided["decision"]) == (1, decision)

    _seed_second_artist(conn)
    # the second pass of artist 2 takes the "unchanged" path, the last one is the owner's
    for artist_id in (2, 2, 1):
        discovery.discover_artist(settings, conn, artist_id, sources=sources)
        assert dict(videos(conn)["aaaaaaaaaa1"]) == decided

    downloadable = {record.video_id for record in download.downloadable_videos(conn)}
    assert ("aaaaaaaaaa1" in downloadable) is (decision == "approved")
    # artist 2 still records its own automatic result
    second = conn.execute(
        "SELECT status, decided_by FROM candidate WHERE artist_id = 2 AND video_id = 'aaaaaaaaaa1'"
    ).fetchone()
    assert (second["status"], second["decided_by"]) == ("auto", "auto")


def test_a_video_without_a_human_decision_still_follows_the_last_artist(
    seeded: tuple[sqlite3.Connection, Settings],
) -> None:
    conn, settings = seeded
    sources = discovery.DiscoverySources(ytmusic=YtMusicAdapter(FakeYTMusic(), attempts=1))
    _seed_second_artist(conn)
    discovery.discover_artists(settings, conn, [1, 2], sources=sources)
    video = videos(conn)["aaaaaaaaaa1"]
    assert (video["artist_id"], video["track_ref_id"], video["decision"]) == (2, 201, "auto")
