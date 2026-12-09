"""Video API + review queue UI: listing, approve/reject, relink and the error paths."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from vibarr import db
from vibarr.api.app import create_app
from vibarr.config import Settings, load_settings

API_KEY = "test-api-key"
NOW = "2026-12-10T00:00:00Z"
SIGNALS = {
    "version": 1,
    "score": 95,
    "decision": "pending",
    "hard_rejects": [],
    "source_match": {"matched": True, "via": "ytmusic_omv", "points": 40},
    "channel_role": {"role": "official", "points": 20},
    "official_marker": {"matched": "Official Music Video", "points": 15},
    "duration": {"track_s": 214, "video_s": 212, "delta_s": -2, "band": 5, "points": 20},
    "release_year": {"album_year": 2010, "published_year": 2010, "points": 5},
    "views": {"video_views": 1000, "artist_median": 900, "points": 5},
    "keywords": {"hits": [], "points": 0},
}


def make_settings(tmp_path: Path, **overrides: str) -> Settings:
    environ = {
        "VIBARR_DB_PATH": str(tmp_path / "config" / "vibarr.db"),
        "VIBARR_MUSIC_DIR": str(tmp_path / "music"),
        "VIBARR_MUSICVIDEOS_DIR": str(tmp_path / "musicvideos"),
        "VIBARR_API_KEY": API_KEY,
        **overrides,
    }
    return load_settings(environ)


def seed(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO artist (id, name, enabled, has_track_files, created_at, updated_at) "
        "VALUES (1, 'Artist One', 1, 1, ?, ?)",
        (NOW, NOW),
    )
    conn.execute(
        "INSERT INTO artist (id, name, enabled, has_track_files, created_at, updated_at) "
        "VALUES (2, 'Artist Two', 1, 1, ?, ?)",
        (NOW, NOW),
    )
    for track_id, artist_id, title in ((101, 1, "Song One"), (201, 2, "Other Song")):
        conn.execute(
            "INSERT INTO track_ref (id, artist_id, title, title_variants, album_title, "
            "album_year, duration_ms, filename, path, created_at, updated_at) "
            "VALUES (?, ?, ?, '[]', 'Album One', 2010, ?, ?, ?, ?, ?)",
            (
                track_id,
                artist_id,
                title,
                214000,
                f"{title}.flac",
                f"/music/{title}.flac",
                NOW,
                NOW,
            ),
        )
    conn.execute(
        "INSERT INTO candidate (id, artist_id, video_id, title, source, views, score, "
        "signals_json, status, created_at, updated_at) "
        "VALUES (1, 1, 'aaaaaaaaaa1', 'Artist One - Song One (Official Music Video)', "
        "'ytmusic_omv', 1000, 95, ?, 'pending', ?, ?)",
        (json.dumps(SIGNALS), NOW, NOW),
    )
    conn.execute(
        "INSERT INTO candidate (id, artist_id, video_id, title, source, views, score, "
        "signals_json, status, created_at, updated_at) "
        "VALUES (2, 1, 'aaaaaaaaaa2', 'Artist One - Unmatched Thing', 'channel_enum', NULL, "
        "40, ?, 'rejected', ?, ?)",
        (json.dumps({**SIGNALS, "score": 40}), NOW, NOW),
    )
    conn.execute(
        "INSERT INTO video (video_id, artist_id, title, song_title, duration_s, status, score, "
        "signals_json, decision, created_at, updated_at) "
        "VALUES ('aaaaaaaaaa1', 1, 'Artist One - Song One (Official Music Video)', "
        "'Song One', 212, 'discovered', 95, ?, NULL, ?, ?)",
        (json.dumps(SIGNALS), NOW, NOW),
    )
    conn.execute(
        "INSERT INTO video (video_id, artist_id, title, song_title, status, score, "
        "signals_json, decision, created_at, updated_at) "
        "VALUES ('aaaaaaaaaa2', 1, 'Artist One - Unmatched Thing', 'Unmatched Thing', "
        "'rejected', 40, ?, 'rejected', ?, ?)",
        (json.dumps({**SIGNALS, "score": 40}), NOW, NOW),
    )
    conn.commit()


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    settings = make_settings(tmp_path)
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    seed(conn)
    conn.close()
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def auth() -> dict[str, str]:
    return {"X-Api-Key": API_KEY}


def test_videos_require_the_api_key(client: TestClient) -> None:
    assert client.get("/api/videos").status_code == 401
    assert client.get("/api/videos", headers={"X-Api-Key": "wrong"}).status_code == 401


def test_list_videos_explains_every_row(client: TestClient) -> None:
    response = client.get("/api/videos", headers=auth())
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    first = next(video for video in body["videos"] if video["video_id"] == "aaaaaaaaaa1")
    assert first["artist"] == "Artist One"
    assert first["score"] == 95
    assert first["decision"] is None
    assert first["unlinked"] is True
    assert first["signals"]["keywords"] == {"hits": [], "points": 0}
    assert first["candidate"]["source"] == "ytmusic_omv"


def test_list_videos_filters_and_validation(client: TestClient) -> None:
    pending = client.get("/api/videos?status=discovered", headers=auth()).json()
    assert pending["total"] == 1
    rejected = client.get("/api/videos?decision=rejected", headers=auth()).json()
    assert rejected["total"] == 1
    by_artist = client.get("/api/videos?artist_id=2", headers=auth()).json()
    assert by_artist["total"] == 0
    page = client.get("/api/videos?limit=1&offset=0", headers=auth()).json()
    assert len(page["videos"]) == 1
    assert page["total"] == 2
    assert client.get("/api/videos?status=nonsense", headers=auth()).status_code == 422
    assert client.get("/api/videos?decision=nonsense", headers=auth()).status_code == 422


def test_approve_records_the_user_decision_and_an_event(client: TestClient) -> None:
    response = client.post("/api/videos/aaaaaaaaaa1/approve", headers=auth())
    assert response.status_code == 200
    body = response.json()
    assert body["decision"] == "approved"
    assert body["status"] == "discovered"
    conn = db.connect(Path(client.app.state.settings.db_path))
    try:
        candidate = conn.execute(
            "SELECT status, decided_by FROM candidate WHERE video_id = 'aaaaaaaaaa1'"
        ).fetchone()
        assert candidate["status"] == "approved"
        assert candidate["decided_by"] == "user"
        event = conn.execute(
            "SELECT payload_json FROM event WHERE kind = 'video_approved'"
        ).fetchone()
        assert json.loads(str(event["payload_json"]))["actor"] == "user"
    finally:
        conn.close()


def test_reject_marks_video_and_candidate(client: TestClient) -> None:
    response = client.post("/api/videos/aaaaaaaaaa1/reject", headers=auth())
    assert response.status_code == 200
    body = response.json()
    assert body["decision"] == "rejected"
    assert body["status"] == "rejected"
    conn = db.connect(Path(client.app.state.settings.db_path))
    try:
        assert (
            conn.execute("SELECT status FROM candidate WHERE video_id = 'aaaaaaaaaa1'").fetchone()[
                "status"
            ]
            == "rejected"
        )
    finally:
        conn.close()


def test_relink_links_an_unlinked_video_to_a_track_of_the_same_artist(
    client: TestClient,
) -> None:
    response = client.post(
        "/api/videos/aaaaaaaaaa1/relink", headers=auth(), json={"track_ref_id": 101}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["track_ref_id"] == 101
    assert body["track_title"] == "Song One"
    assert body["unlinked"] is False
    assert body["match_confidence"] == pytest.approx(0.6)
    assert body["version_note"] == "relinked by user"
    conn = db.connect(Path(client.app.state.settings.db_path))
    try:
        event = conn.execute(
            "SELECT payload_json FROM event WHERE kind = 'video_relinked'"
        ).fetchone()
        payload = json.loads(str(event["payload_json"]))
        assert payload["old_track_ref_id"] is None
        assert payload["new_track_ref_id"] == 101
        assert payload["actor"] == "user"
        assert (
            conn.execute(
                "SELECT track_ref_id FROM candidate WHERE video_id = 'aaaaaaaaaa1'"
            ).fetchone()["track_ref_id"]
            == 101
        )
    finally:
        conn.close()


def test_relink_rejects_a_track_from_another_artist(client: TestClient) -> None:
    response = client.post(
        "/api/videos/aaaaaaaaaa1/relink", headers=auth(), json={"track_ref_id": 201}
    )
    assert response.status_code == 422
    assert "different artist" in response.json()["detail"]


def test_relink_and_approve_report_missing_rows(client: TestClient) -> None:
    assert (
        client.post(
            "/api/videos/aaaaaaaaaa1/relink", headers=auth(), json={"track_ref_id": 999}
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/videos/no-such-video/relink", headers=auth(), json={"track_ref_id": 101}
        ).status_code
        == 404
    )
    assert client.post("/api/videos/no-such-video/approve", headers=auth()).status_code == 404
    assert client.post("/api/videos/no-such-video/reject", headers=auth()).status_code == 404
    assert client.get("/api/videos/no-such-video", headers=auth()).status_code == 404


def test_relink_body_is_validated(client: TestClient) -> None:
    assert client.post("/api/videos/aaaaaaaaaa1/relink", headers=auth(), json={}).status_code == 422
    assert (
        client.post(
            "/api/videos/aaaaaaaaaa1/relink",
            headers=auth(),
            json={"track_ref_id": 101, "extra": 1},
        ).status_code
        == 422
    )


def test_review_queue_page_lists_pending_candidates(client: TestClient) -> None:
    page = client.get("/ui/review")
    assert page.status_code == 200
    assert "Artist One - Song One (Official Music Video)" in page.text
    assert "aaaaaaaaaa2" not in page.text
    assert "source match" in page.text


def test_videos_page_offers_the_link_to_track_action(client: TestClient) -> None:
    page = client.get("/ui/videos")
    assert page.status_code == 200
    assert "link to track" in page.text.lower()
    assert "Song One" in page.text


def test_review_form_approves_then_leaves_the_queue(client: TestClient) -> None:
    response = client.post("/ui/review/aaaaaaaaaa1/approve", follow_redirects=False)
    assert response.status_code == 303
    page = client.get("/ui/review")
    assert "aaaaaaaaaa1" not in page.text


def test_videos_form_relinks(client: TestClient) -> None:
    response = client.post(
        "/ui/videos/aaaaaaaaaa1/relink", data={"track_ref_id": "101"}, follow_redirects=False
    )
    assert response.status_code == 303
    body = client.get("/api/videos/aaaaaaaaaa1", headers=auth()).json()
    assert body["track_ref_id"] == 101


def test_ui_password_turns_on_basic_auth(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, VIBARR_UI_PASSWORD="secret")
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    seed(conn)
    conn.close()
    with TestClient(create_app(settings)) as protected:
        assert protected.get("/ui/review").status_code == 401
        assert protected.get("/ui/review", auth=("vibarr", "secret")).status_code == 200
