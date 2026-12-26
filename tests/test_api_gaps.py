"""The REST gaps filled for agent access (VIBARR-18 M3, plan R1-R6)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from test_ui_review_navigation import V1, V2, V3, V4, V5, V6, V7, make_settings, seed

from vibarr import db
from vibarr.api.app import create_app
from vibarr.api.routes_artists import artist_summaries
from vibarr.api.routes_videos import select_pending
from vibarr.config import Settings

KEY = {"X-Api-Key": "test-api-key"}


def _client(settings: Settings) -> TestClient:
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    seed(conn)
    conn.close()
    return TestClient(create_app(settings), headers=KEY)


def test_artists_can_be_filtered_and_paged(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with _client(settings) as client:
        conn = db.connect(settings.db_path)
        conn.execute("UPDATE artist SET enabled = 0 WHERE id = 2")
        everyone = artist_summaries(conn)
        conn.close()

        def names(query: str) -> list[str]:
            response = client.get(f"/api/artists{query}")
            assert response.status_code == 200
            return [artist["name"] for artist in response.json()]

        assert client.get("/api/artists").json() == everyone
        assert names("?q=TWO") == ["Artist Two"]
        assert names("?enabled=true") == ["Artist One"]
        assert names("?enabled=false") == ["Artist Two"]
        assert names("?limit=1") == ["Artist One"]
        assert names("?limit=1&offset=1") == ["Artist Two"]
        assert names("?offset=2") == []
        assert client.get("/api/artists?limit=0").status_code == 422


def test_videos_take_every_filter(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with _client(settings) as client:
        conn = db.connect(settings.db_path)
        conn.execute("UPDATE video SET error_class = 'bot_check' WHERE video_id = ?", (V2,))
        _, queue = select_pending(conn)
        conn.close()

        def ids(query: str) -> list[str]:
            response = client.get(f"/api/videos?{query}")
            assert response.status_code == 200, response.text
            return [video["video_id"] for video in response.json()["videos"]]

        assert ids("pending=true") == [str(row["video_id"]) for row in queue]
        assert ids("pending=true&status=discovered") == ids("pending=true")
        assert set(ids("content_class=official_lyric")) == {V2, V3}
        assert ids("content_class=official_lyric&error_class=bot_check") == [V2]
        assert ids("error_class=bot_check") == [V2]
        assert ids("album=R%26B%20%231") == [V6]
        assert set(ids("album=Album%20One")) == {V6}
        assert ids("track_ref_id=101") == [V6]
        assert ids("track_ref_id=101&status=rejected") == []
        assert set(ids("pending=true&artist_id=1")) == {V1, V2, V3, V4}
        assert ids("pending=true&content_class=official_music_video&artist_id=2") == [V5]
        assert V7 not in ids("pending=true")
        for query in (
            "content_class=nonsense",
            "pending=true&status=failed",
            "pending=true&decision=auto",
            "status=nonsense",
            "decision=nonsense",
        ):
            assert client.get(f"/api/videos?{query}").status_code == 422, query


def test_an_artists_tracks_are_listed_for_relink(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with _client(settings) as client:
        body = client.get("/api/artists/1/tracks").json()
        assert (body["artist_id"], body["total"]) == (1, 2)
        assert body["tracks"][0] == {
            "track_ref_id": 101,
            "title": "Song One",
            "album": "Album One",
            "year": None,
            "duration_s": 214.0,
            "has_file": True,
        }
        found = client.get("/api/artists/1/tracks?q=TWO").json()
        assert [track["track_ref_id"] for track in found["tracks"]] == [102]
        page = client.get("/api/artists/1/tracks?limit=1&offset=1").json()
        assert (page["total"], [track["track_ref_id"] for track in page["tracks"]]) == (2, [102])
        assert client.get("/api/artists/99/tracks").status_code == 404

        linked = client.post(
            f"/api/videos/{V3}/relink", json={"track_ref_id": found["tracks"][0]["track_ref_id"]}
        )
        assert linked.status_code == 200
        assert linked.json()["track_ref_id"] == 102
