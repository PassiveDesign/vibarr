"""Artist import end-to-end: fixtures → SQLite → API/UI, plus the worker state machine."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from vibarr import db, sync, worker
from vibarr.adapters.base import AdapterError
from vibarr.adapters.lidarr import LidarrAdapter, LidarrAlbum, LidarrArtist, LidarrTrack
from vibarr.adapters.plex import PlexAdapter
from vibarr.api.app import create_app
from vibarr.config import Settings, load_settings

LIDARR_FIXTURES = Path(__file__).parent / "fixtures" / "lidarr"
PLEX_FIXTURES = Path(__file__).parent / "fixtures" / "plex"
CID_ONE = "UCFIXTURE0000000000000A1"
CID_TWO = "UCFIXTURE0000000000000A2"
API_KEY = "test-api-key"


def make_settings(tmp_path: Path, **overrides: str) -> Settings:
    environ = {
        "VIBARR_DB_PATH": str(tmp_path / "config" / "vibarr.db"),
        "VIBARR_MUSIC_DIR": "/music",
        "VIBARR_MUSICVIDEOS_DIR": str(tmp_path / "musicvideos"),
        "VIBARR_API_KEY": API_KEY,
        **overrides,
    }
    return load_settings(environ)


def make_conn(settings: Settings) -> sqlite3.Connection:
    db.migrate(settings.db_path)
    return db.connect(settings.db_path)


def run_lidarr_import(settings: Settings) -> sync.SyncReport:
    conn = make_conn(settings)
    try:
        return sync.sync_all(settings, conn, lidarr=LidarrAdapter.from_fixtures(LIDARR_FIXTURES))
    finally:
        conn.close()


def artist_rows(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {
        str(row["name"]): row
        for row in conn.execute("SELECT * FROM artist ORDER BY name").fetchall()
    }


def test_import_stores_artists_and_every_listed_track(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    report = run_lidarr_import(settings)
    assert report.artists_seen == 4
    assert report.artists_inserted == 4
    assert report.tracks_inserted == 5
    assert report.tracks_fileless == 1
    assert report.tracks_skipped_fileless == 0
    assert report.tracks_skipped_no_path == 0

    conn = make_conn(settings)
    artists = artist_rows(conn)
    assert list(artists) == ["Artist Four", "Artist One", "Artist Three", "Artist Two"]
    assert int(artists["Artist One"]["enabled"]) == 1
    assert int(artists["Artist One"]["has_track_files"]) == 1
    assert int(artists["Artist One"]["monitored"]) == 1
    assert int(artists["Artist Two"]["enabled"]) == 1
    # No track files + inline output ⇒ stored and visible, not swept.
    assert int(artists["Artist Three"]["enabled"]) == 0
    # Unmonitored in Lidarr ⇒ disabled.
    assert int(artists["Artist Four"]["monitored"]) == 0
    assert int(artists["Artist Four"]["enabled"]) == 0

    tracks = conn.execute("SELECT * FROM track_ref ORDER BY id").fetchall()
    assert [str(row["title"]) for row in tracks] == [
        "Track One",
        "Track Two",
        "Track Three",
        "Track Two",
        "Track Four",
    ]
    assert str(tracks[0]["filename"]) == "Artist One - Album One - 01 - Track One.flac"
    assert str(tracks[0]["path"]) == (
        "/music/Artist One/Album One (2010)/Artist One - Album One - 01 - Track One.flac"
    )
    assert str(tracks[1]["filename"]) == "Artist One - Album One - 02 - Track Two.flac"
    assert int(tracks[0]["duration_ms"]) == 215000
    assert str(tracks[0]["album_title"]) == "Album One"
    assert int(tracks[0]["album_year"]) == 2010
    fileless = conn.execute("SELECT * FROM track_ref WHERE lidarr_track_id = 13").fetchone()
    assert (int(fileless["has_file"]), fileless["filename"], fileless["path"]) == (0, "", "")


def test_import_is_idempotent(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    run_lidarr_import(settings)
    second = run_lidarr_import(settings)
    assert second.artists_inserted == 0
    assert second.artists_updated == 4
    assert second.tracks_inserted == 0
    assert second.tracks_updated == 5
    conn = make_conn(settings)
    assert conn.execute("SELECT COUNT(*) FROM artist").fetchone()[0] == 4
    assert conn.execute("SELECT COUNT(*) FROM track_ref").fetchone()[0] == 5


def test_path_parity_mismatch_is_recorded(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, VIBARR_MUSIC_DIR=str(tmp_path / "music"))
    report = run_lidarr_import(settings)
    assert report.path_parity_failures == 4
    conn = make_conn(settings)
    events = conn.execute("SELECT payload_json FROM event WHERE kind = 'path_parity'").fetchall()
    assert len(events) == 4
    assert "music_dir" in str(events[0]["payload_json"])


def test_skip_rule_can_be_disabled(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, VIBARR_SKIP_ARTISTS_WITHOUT_TRACKS="false")
    run_lidarr_import(settings)
    conn = make_conn(settings)
    assert int(artist_rows(conn)["Artist Three"]["enabled"]) == 1


def test_plex_import_maps_mbid_and_falls_back_to_name(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    sync.sync_from_lidarr(settings, conn, LidarrAdapter.from_fixtures(LIDARR_FIXTURES))
    report = sync.sync_from_plex(settings, conn, PlexAdapter.from_fixtures(PLEX_FIXTURES))
    conn.close()
    assert report.artists_seen == 2
    rows = artist_rows(make_conn(settings))
    assert str(rows["Artist Two"]["plex_rating_key"]) == "901"
    assert str(rows["Artist Two"]["mbid"]) == "00000000-0000-0000-0000-000000000002"
    assert str(rows["Artist One"]["plex_rating_key"]) == "902"
    assert str(rows["Artist One"]["mbid"]) == "00000000-0000-0000-0000-000000000001"


def test_worker_runs_a_job_and_marks_it_done(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    seen: list[dict[str, object]] = []

    def handler(_settings: Settings, _conn: sqlite3.Connection, payload: object) -> None:
        seen.append({"payload": payload})

    job_id = worker.enqueue(conn, "sync_tracks", {"artist_id": 1})
    result_id = worker.run_once(settings, conn, {"sync_tracks": handler})  # type: ignore[dict-item]
    assert result_id == job_id
    row = conn.execute("SELECT state, attempts FROM job WHERE id = ?", (job_id,)).fetchone()
    assert str(row["state"]) == "done"
    assert int(row["attempts"]) == 1
    assert seen


def test_worker_failure_schedules_a_retry(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)

    def failing(_settings: Settings, _conn: sqlite3.Connection, payload: object) -> None:
        raise RuntimeError("boom")

    job_id = worker.enqueue(conn, "sync_tracks", {"artist_id": 1})
    worker.run_once(settings, conn, {"sync_tracks": failing})  # type: ignore[dict-item]
    row = conn.execute(
        "SELECT state, next_attempt_at, error FROM job WHERE id = ?", (job_id,)
    ).fetchone()
    assert str(row["state"]) == "failed"
    assert row["next_attempt_at"] is not None
    assert "RuntimeError" in str(row["error"])


def test_requeue_running_jobs(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    job_id = worker.enqueue(conn, "sync_artists")
    conn.execute("UPDATE job SET state = 'running' WHERE id = ?", (job_id,))
    assert worker.requeue_running(conn) == 1
    assert (
        str(conn.execute("SELECT state FROM job WHERE id = ?", (job_id,)).fetchone()[0]) == "queued"
    )


def _seeded_client(settings: Settings) -> TestClient:
    run_lidarr_import(settings)
    return TestClient(create_app(settings))


def test_api_requires_the_key(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with _seeded_client(settings) as client:
        assert client.get("/api/artists").status_code == 401
        assert client.get("/api/stats").status_code == 401
        allowed = client.get("/api/artists", headers={"X-Api-Key": API_KEY})
    assert allowed.status_code == 200
    assert len(allowed.json()) == 4
    first = allowed.json()[0]
    assert {"id", "name", "enabled", "counts", "channels"} <= set(first)
    assert first["counts"] == {"found": 0, "downloaded": 0, "unlinked": 0, "failed": 0}


def test_stats_has_the_exact_shape(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with _seeded_client(settings) as client:
        body = client.get("/api/stats", headers={"X-Api-Key": API_KEY}).json()
    assert body["artists"] == {"total": 4, "enabled": 2}
    assert body["videos"]["total"] == 0
    assert set(body["videos"]["by_status"]) == {
        "discovered",
        "queued",
        "downloading",
        "downloaded",
        "unlinked",
        "failed",
        "skipped",
        "rejected",
        "ignored",
    }
    assert body["candidates"]["total"] == 0
    assert set(body["candidates"]["by_status"]) == {"pending", "auto", "approved", "rejected"}
    assert body["jobs"]["total"] == 0
    assert set(body["jobs"]["by_state"]) == {
        "queued",
        "running",
        "done",
        "failed",
        "cancelled",
        "dead",
    }


def test_channel_override_persists_across_restart(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with _seeded_client(settings) as client:
        artists = client.get("/api/artists", headers={"X-Api-Key": API_KEY}).json()
        artist_one = next(entry for entry in artists if entry["name"] == "Artist One")
        created = client.post(
            f"/api/artists/{artist_one['id']}/channels",
            headers={"X-Api-Key": API_KEY},
            json={"url": f"https://www.youtube.com/channel/{CID_TWO}", "role": "vevo"},
        )
        assert created.status_code == 201
        channel = created.json()["channel"]
        assert channel["channel_id"] == CID_TWO
        assert channel["role"] == "vevo"
        assert channel["source"] == "override"
        assert channel["approved_by"] == "user"
        assert channel["verified"] is True

        listed = client.get(
            f"/api/artists/{artist_one['id']}/channels", headers={"X-Api-Key": API_KEY}
        ).json()
        assert [entry["channel_id"] for entry in listed["channels"]] == [CID_TWO]

    # A fresh application instance over the same database still sees the override.
    with TestClient(create_app(settings)) as restarted:
        artists = restarted.get("/api/artists", headers={"X-Api-Key": API_KEY}).json()
        artist_one = next(entry for entry in artists if entry["name"] == "Artist One")
        channels = artist_one["channels"]
        assert [(entry["channel_id"], entry["source"]) for entry in channels] == [
            (CID_TWO, "override")
        ]


def test_channel_post_rejects_non_youtube_url(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with _seeded_client(settings) as client:
        artists = client.get("/api/artists", headers={"X-Api-Key": API_KEY}).json()
        response = client.post(
            f"/api/artists/{artists[0]['id']}/channels",
            headers={"X-Api-Key": API_KEY},
            json={"url": "https://vimeo.com/nope"},
        )
    assert response.status_code == 422


def test_sync_endpoint_queues_a_job(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with _seeded_client(settings) as client:
        artists = client.get("/api/artists", headers={"X-Api-Key": API_KEY}).json()
        response = client.post(
            f"/api/artists/{artists[0]['id']}/sync", headers={"X-Api-Key": API_KEY}
        )
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "queued"
    conn = make_conn(settings)
    row = conn.execute(
        "SELECT type, state, payload_json FROM job WHERE id = ?", (body["job_id"],)
    ).fetchone()
    assert str(row["type"]) == "sync_tracks"
    assert str(row["state"]) == "queued"
    assert "artist_id" in str(row["payload_json"])


def test_ui_artist_grid_renders(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with _seeded_client(settings) as client:
        response = client.get("/ui/artists")
    assert response.status_code == 200
    assert "Artist One" in response.text
    assert "Artist Three" in response.text
    assert "downloaded" in response.text
    assert "Add / override" in response.text


def test_ui_basic_auth_when_password_is_set(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, VIBARR_UI_PASSWORD="lan-only-password")
    run_lidarr_import(settings)
    with TestClient(create_app(settings)) as client:
        assert client.get("/ui/artists").status_code == 401
        assert client.get("/ui/artists", auth=("vibarr", "wrong")).status_code == 401
        allowed = client.get("/ui/artists", auth=("vibarr", "lan-only-password"))
    assert allowed.status_code == 200


def test_unknown_artist_is_404(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with _seeded_client(settings) as client:
        response = client.get("/api/artists/9999/channels", headers={"X-Api-Key": API_KEY})
    assert response.status_code == 404


def test_missing_lidarr_configuration_is_reported(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    with pytest.raises(AdapterError):
        sync.sync_all(settings, conn)
    conn.close()


def _upsert(
    conn: sqlite3.Connection, *, monitored: bool = True, has_track_files: bool | None = True
) -> int:
    artist_id, _ = sync.upsert_artist(
        conn,
        name="Artist One",
        mbid="fixture-mbid",
        sort_name=None,
        lidarr_artist_id=None,
        plex_rating_key=None,
        monitored=monitored,
        overview=None,
        has_track_files=has_track_files,
        skip_without_tracks=has_track_files is not None,
    )
    return artist_id


def _enabled(conn: sqlite3.Connection, artist_id: int) -> int:
    row = conn.execute("SELECT enabled FROM artist WHERE id = ?", (artist_id,)).fetchone()
    return int(row["enabled"])


def test_artist_is_enabled_once_track_files_appear(tmp_path: Path) -> None:
    conn = make_conn(make_settings(tmp_path))
    artist_id = _upsert(conn, has_track_files=False)
    assert _enabled(conn, artist_id) == 0
    assert _upsert(conn, has_track_files=True) == artist_id
    assert _enabled(conn, artist_id) == 1
    conn.close()


def test_artist_is_enabled_once_monitored_again(tmp_path: Path) -> None:
    conn = make_conn(make_settings(tmp_path))
    artist_id = _upsert(conn, monitored=False)
    assert _enabled(conn, artist_id) == 0
    assert _upsert(conn, monitored=True) == artist_id
    assert _enabled(conn, artist_id) == 1
    conn.close()


def test_plex_pass_does_not_re_enable_an_artist_lidarr_disabled(tmp_path: Path) -> None:
    conn = make_conn(make_settings(tmp_path))
    artist_id = _upsert(conn, monitored=False)
    assert _upsert(conn, monitored=True, has_track_files=None) == artist_id
    assert _enabled(conn, artist_id) == 0
    conn.close()


class NamesakeLidarr(LidarrAdapter):
    """Two different artists called ``Same Name`` with one track each."""

    def __init__(self) -> None:
        """No transport: every read below is answered from memory."""

    def artists(self) -> tuple[LidarrArtist, ...]:
        return tuple(
            LidarrArtist(
                id=number,
                name="Same Name",
                mbid=f"fixture-mbid-{number}",
                sort_name=None,
                monitored=True,
                overview=None,
                links=(),
                track_file_count=1,
            )
            for number in (1, 2)
        )

    def tracks(self, artist_id: int) -> tuple[LidarrTrack, ...]:
        return (
            LidarrTrack(
                id=artist_id * 10,
                artist_id=artist_id,
                album_id=None,
                mbid=None,
                title=f"Track {artist_id}",
                duration_ms=None,
                absolute_track_number=1,
                has_file=True,
                track_file_id=artist_id * 10,
                path=f"/music/Same Name/Album {artist_id}/01 - Track {artist_id}.flac",
            ),
        )

    def albums(self, artist_id: int) -> dict[int, LidarrAlbum]:
        return {}


def _upsert_namesake(
    conn: sqlite3.Connection,
    *,
    mbid: str | None = None,
    lidarr_artist_id: int | None = None,
    plex_rating_key: str | None = None,
) -> int:
    artist_id, _ = sync.upsert_artist(
        conn,
        name="Same Name",
        mbid=mbid,
        sort_name=None,
        lidarr_artist_id=lidarr_artist_id,
        plex_rating_key=plex_rating_key,
        monitored=True,
        overview=None,
        has_track_files=None,
        skip_without_tracks=False,
    )
    return artist_id


def _artist_ids(conn: sqlite3.Connection) -> dict[tuple[str | None, int | None], int]:
    rows = conn.execute("SELECT id, mbid, lidarr_artist_id FROM artist").fetchall()
    return {(row["mbid"], row["lidarr_artist_id"]): int(row["id"]) for row in rows}


def _track_owners(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute(
        "SELECT t.title, a.mbid FROM track_ref t JOIN artist a ON a.id = t.artist_id"
    ).fetchall()
    return {str(row["title"]): str(row["mbid"]) for row in rows}


NAMESAKE_KEYS = {("fixture-mbid-1", 1), ("fixture-mbid-2", 2)}
NAMESAKE_TRACKS = {"Track 1": "fixture-mbid-1", "Track 2": "fixture-mbid-2"}


def test_namesakes_from_lidarr_stay_separate_across_syncs(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    first = sync.sync_from_lidarr(settings, conn, NamesakeLidarr())
    assert (first.artists_inserted, first.artists_updated) == (2, 0)
    ids = _artist_ids(conn)
    assert set(ids) == NAMESAKE_KEYS
    assert _track_owners(conn) == NAMESAKE_TRACKS

    second = sync.sync_from_lidarr(settings, conn, NamesakeLidarr())
    assert (second.artists_inserted, second.artists_updated) == (0, 2)
    assert _artist_ids(conn) == ids
    assert _track_owners(conn) == NAMESAKE_TRACKS
    conn.close()


def test_namesakes_merged_by_an_older_version_split_on_the_next_sync(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    adapter = NamesakeLidarr()
    merged = _upsert_namesake(conn, mbid="fixture-mbid-2", lidarr_artist_id=2)
    sync.import_tracks(settings, conn, merged, adapter.tracks(1) + adapter.tracks(2), {})

    sync.sync_from_lidarr(settings, conn, adapter)
    ids = _artist_ids(conn)
    assert set(ids) == NAMESAKE_KEYS
    assert ids[("fixture-mbid-2", 2)] == merged
    assert _track_owners(conn) == NAMESAKE_TRACKS
    conn.close()


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param(
            {"mbid": "fixture-mbid-1", "lidarr_artist_id": 1},
            {"mbid": "fixture-mbid-2", "plex_rating_key": "902"},
            id="mbid",
        ),
        pytest.param({"lidarr_artist_id": 1}, {"lidarr_artist_id": 2}, id="lidarr-id"),
    ],
)
def test_namesake_with_a_conflicting_id_gets_its_own_row(
    tmp_path: Path, first: dict[str, object], second: dict[str, object]
) -> None:
    conn = make_conn(make_settings(tmp_path))
    first_id = _upsert_namesake(conn, **first)  # type: ignore[arg-type]
    second_id = _upsert_namesake(conn, **second)  # type: ignore[arg-type]
    assert second_id != first_id
    assert _upsert_namesake(conn, **first) == first_id  # type: ignore[arg-type]
    assert _upsert_namesake(conn, **second) == second_id  # type: ignore[arg-type]
    conn.close()


def test_namesake_match_skips_a_conflicting_row_for_a_compatible_one(tmp_path: Path) -> None:
    conn = make_conn(make_settings(tmp_path))
    conflicting = _upsert_namesake(conn, mbid="fixture-mbid-1", lidarr_artist_id=1)
    compatible = conn.execute(
        "INSERT INTO artist (name, plex_rating_key, created_at, updated_at) "
        "VALUES ('Same Name', '902', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
    ).lastrowid
    assert compatible != conflicting
    assert _upsert_namesake(conn, mbid="fixture-mbid-2", lidarr_artist_id=2) == compatible
    assert set(_artist_ids(conn)) == NAMESAKE_KEYS
    conn.close()


def test_name_match_still_adopts_a_namesake_row_without_ids(tmp_path: Path) -> None:
    conn = make_conn(make_settings(tmp_path))
    plex_only = _upsert_namesake(conn, plex_rating_key="902")
    assert _upsert_namesake(conn, mbid="fixture-mbid-1", lidarr_artist_id=1) == plex_only
    assert _artist_ids(conn) == {("fixture-mbid-1", 1): plex_only}
    conn.close()


class OneTrackLidarr(LidarrAdapter):
    """One artist with one track whose file state the test sets."""

    def __init__(
        self, *, has_file: bool = False, track_file_id: int = 0, path: str | None = None
    ) -> None:
        """No transport: every read below is answered from memory."""
        self.has_file = has_file
        self.track_file_id = track_file_id
        self.path = path

    def artists(self) -> tuple[LidarrArtist, ...]:
        return (
            LidarrArtist(
                id=1,
                name="Artist One",
                mbid="fixture-mbid-1",
                sort_name=None,
                monitored=True,
                overview=None,
                links=(),
                track_file_count=int(self.has_file),
            ),
        )

    def tracks(self, artist_id: int) -> tuple[LidarrTrack, ...]:
        return (
            LidarrTrack(
                id=10,
                artist_id=artist_id,
                album_id=None,
                mbid=None,
                title="Track One",
                duration_ms=215000,
                absolute_track_number=1,
                has_file=self.has_file,
                track_file_id=self.track_file_id,
                path=self.path,
            ),
        )

    def albums(self, artist_id: int) -> dict[int, LidarrAlbum]:
        return {}


TRACK_PATH = "/music/Artist One/Album One/01 - Track One.flac"


def _track_row(conn: sqlite3.Connection) -> tuple[int, int, str, str]:
    row = conn.execute("SELECT id, has_file, filename, path FROM track_ref").fetchone()
    return int(row["id"]), int(row["has_file"]), str(row["filename"]), str(row["path"])


def test_a_fileless_track_that_gains_a_file_updates_in_place(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    sync.sync_from_lidarr(settings, conn, OneTrackLidarr())
    track_id, has_file, filename, path = _track_row(conn)
    assert (has_file, filename, path) == (0, "", "")

    with_file = OneTrackLidarr(has_file=True, track_file_id=5, path=TRACK_PATH)
    sync.sync_from_lidarr(settings, conn, with_file)
    assert _track_row(conn) == (track_id, 1, "01 - Track One.flac", TRACK_PATH)
    conn.close()


def test_a_track_that_loses_its_file_stays_in_the_catalogue(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    with_file = OneTrackLidarr(has_file=True, track_file_id=5, path=TRACK_PATH)
    sync.sync_from_lidarr(settings, conn, with_file)
    track_id = _track_row(conn)[0]
    conn.execute(
        "INSERT INTO video (video_id, artist_id, content_type, title, status, track_ref_id, "
        "created_at, updated_at) VALUES ('aaaaaaaaaa1', 1, 'music_video', 'Track One', "
        "'discovered', ?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
        (track_id,),
    )

    sync.sync_from_lidarr(settings, conn, OneTrackLidarr())
    assert _track_row(conn) == (track_id, 0, "", "")
    linked = conn.execute("SELECT track_ref_id FROM video").fetchone()
    assert int(linked["track_ref_id"]) == track_id
    conn.close()


def test_a_missing_trackfile_path_keeps_the_stored_path(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = make_conn(settings)
    with_file = OneTrackLidarr(has_file=True, track_file_id=5, path=TRACK_PATH)
    sync.sync_from_lidarr(settings, conn, with_file)
    before = _track_row(conn)

    report = sync.sync_from_lidarr(
        settings, conn, OneTrackLidarr(has_file=True, track_file_id=5, path=None)
    )
    assert report.tracks_skipped_no_path == 1
    assert _track_row(conn) == before
    conn.close()
