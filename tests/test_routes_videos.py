"""Video API + review queue UI: listing, approve/reject, relink and the error paths."""

from __future__ import annotations

import asyncio
import inspect
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from vibarr import channels, db, worker
from vibarr.api import routes_videos
from vibarr.api.app import create_app
from vibarr.config import Settings, load_settings
from vibarr.ui import routes as ui_routes

API_KEY = "test-api-key"
NOW = "2026-12-10T00:00:00Z"
SIGNALS = {
    "version": 2,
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
    "content_class": None,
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
        "signals_json, decision, content_class, created_at, updated_at) "
        "VALUES ('aaaaaaaaaa2', 1, 'Artist One - Unmatched Thing', 'Unmatched Thing', "
        "'rejected', 40, ?, 'rejected', 'official_lyric', ?, ?)",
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
    with TestClient(create_app(settings), headers={"Origin": "http://testserver"}) as test_client:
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


def _conn(client: TestClient) -> sqlite3.Connection:
    return db.connect(Path(client.app.state.settings.db_path))


def test_video_payload_carries_the_failure_fields(client: TestClient) -> None:
    body = client.get("/api/videos/aaaaaaaaaa1", headers=auth()).json()
    assert {"error_message", "failed_at", "failure_count", "ignored_at"} <= set(body)
    assert body["error_message"] is None
    assert body["failed_at"] is None
    assert body["failure_count"] == 0
    assert body["ignored_at"] is None
    conn = _conn(client)
    try:
        conn.execute(
            "UPDATE video SET status = 'failed', error_class = 'removed', "
            "error_message = 'Video unavailable', failed_at = ?, failure_count = 2 WHERE "
            "video_id = 'aaaaaaaaaa1'",
            (NOW,),
        )
        conn.commit()
    finally:
        conn.close()
    failed = client.get("/api/videos/aaaaaaaaaa1", headers=auth()).json()
    assert failed["error_class"] == "removed"
    assert failed["error_message"] == "Video unavailable"
    assert failed["failed_at"] == NOW
    assert failed["failure_count"] == 2


def test_retry_from_failed_creates_a_job_and_clears_the_fields(client: TestClient) -> None:
    conn = _conn(client)
    try:
        conn.execute(
            "UPDATE video SET status = 'failed', decision = NULL, error_class = 'bot_check', "
            "error_message = 'confirm you are not a bot', failed_at = ?, failure_count = 2 "
            "WHERE video_id = 'aaaaaaaaaa1'",
            (NOW,),
        )
        conn.commit()
    finally:
        conn.close()
    response = client.post("/api/videos/aaaaaaaaaa1/retry", headers=auth())
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"video", "job_id", "job_created"}
    assert body["job_created"] is True
    job_id = body["job_id"]
    video = body["video"]
    assert video["status"] == "queued"
    assert video["decision"] == "approved"
    assert video["error_class"] is None
    assert video["error_message"] is None
    assert video["failed_at"] is None
    assert video["ignored_at"] is None
    conn = _conn(client)
    try:
        job = conn.execute(
            "SELECT type, state, priority, attempts, payload_json FROM job WHERE id = ?",
            (job_id,),
        ).fetchone()
        assert job is not None
        assert job["type"] == "download"
        assert job["state"] == "queued"
        assert int(job["priority"]) == 0
        assert int(job["attempts"]) == 0
        assert json.loads(str(job["payload_json"])) == {"video_id": "aaaaaaaaaa1"}
        candidate = conn.execute(
            "SELECT status, decided_by FROM candidate WHERE video_id = 'aaaaaaaaaa1'"
        ).fetchone()
        assert candidate is not None
        assert candidate["status"] == "approved"
        assert candidate["decided_by"] == "user"
        event = conn.execute(
            "SELECT payload_json FROM event WHERE kind = 'video_retried'"
        ).fetchone()
        assert event is not None
        payload = json.loads(str(event["payload_json"]))
        assert payload["actor"] == "user"
        assert payload["previous_status"] == "failed"
        assert payload["previous_error_class"] == "bot_check"
        assert payload["job_id"] == job_id
        assert payload["job_created"] is True
    finally:
        conn.close()


def test_retry_from_ignored_clears_ignored_at(client: TestClient) -> None:
    conn = _conn(client)
    try:
        conn.execute(
            "UPDATE video SET status = 'ignored', ignored_at = ?, error_class = 'removed' "
            "WHERE video_id = 'aaaaaaaaaa1'",
            (NOW,),
        )
        conn.commit()
    finally:
        conn.close()
    response = client.post("/api/videos/aaaaaaaaaa1/retry", headers=auth())
    assert response.status_code == 200
    video = response.json()["video"]
    assert video["status"] == "queued"
    assert video["ignored_at"] is None
    assert video["error_class"] is None
    conn = _conn(client)
    try:
        event = conn.execute(
            "SELECT payload_json FROM event WHERE kind = 'video_retried'"
        ).fetchone()
        assert event is not None
        assert json.loads(str(event["payload_json"]))["previous_status"] == "ignored"
    finally:
        conn.close()


def test_retry_reuses_an_already_queued_job(client: TestClient) -> None:
    conn = _conn(client)
    try:
        conn.execute("UPDATE video SET status = 'failed' WHERE video_id = 'aaaaaaaaaa1'")
        existing_id = worker.enqueue(conn, "download", {"video_id": "aaaaaaaaaa1"})
        conn.commit()
    finally:
        conn.close()
    response = client.post("/api/videos/aaaaaaaaaa1/retry", headers=auth())
    assert response.status_code == 200
    body = response.json()
    assert body["job_created"] is False
    assert body["job_id"] == existing_id
    conn = _conn(client)
    try:
        count = int(conn.execute("SELECT COUNT(*) FROM job WHERE type = 'download'").fetchone()[0])
    finally:
        conn.close()
    assert count == 1


@pytest.mark.parametrize(
    "status_value",
    ["discovered", "queued", "downloading", "downloaded", "unlinked", "skipped", "rejected"],
)
def test_retry_is_422_for_other_statuses(client: TestClient, status_value: str) -> None:
    conn = _conn(client)
    try:
        conn.execute("UPDATE video SET status = ? WHERE video_id = 'aaaaaaaaaa1'", (status_value,))
        conn.commit()
    finally:
        conn.close()
    response = client.post("/api/videos/aaaaaaaaaa1/retry", headers=auth())
    assert response.status_code == 422
    assert "only failed or ignored videos can be retried" in response.json()["detail"]


def test_ignore_from_discovered_and_from_failed(client: TestClient) -> None:
    response = client.post("/api/videos/aaaaaaaaaa1/ignore", headers=auth())
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ignored"
    assert body["ignored_at"] is not None
    conn = _conn(client)
    try:
        event = conn.execute(
            "SELECT payload_json FROM event WHERE kind = 'video_ignored'"
        ).fetchone()
        assert event is not None
        first = json.loads(str(event["payload_json"]))
        assert first["previous_status"] == "discovered"
        conn.execute(
            "UPDATE video SET status = 'failed', ignored_at = NULL, error_class = 'age_gated', "
            "error_message = 'sign in to confirm your age', failed_at = ?, failure_count = 1 "
            "WHERE video_id = 'aaaaaaaaaa1'",
            (NOW,),
        )
        conn.commit()
    finally:
        conn.close()
    response = client.post("/api/videos/aaaaaaaaaa1/ignore", headers=auth())
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ignored"
    assert body["error_class"] == "age_gated"
    assert body["error_message"] == "sign in to confirm your age"
    assert body["failed_at"] == NOW
    conn = _conn(client)
    try:
        events = conn.execute(
            "SELECT payload_json FROM event WHERE kind = 'video_ignored' ORDER BY id"
        ).fetchall()
        second = json.loads(str(events[-1]["payload_json"]))
        assert second["previous_status"] == "failed"
        assert second["error_class"] == "age_gated"
    finally:
        conn.close()


def test_ignore_cancels_a_queued_download_job(client: TestClient) -> None:
    conn = _conn(client)
    try:
        job_id = worker.enqueue(conn, "download", {"video_id": "aaaaaaaaaa1"})
        conn.commit()
    finally:
        conn.close()
    response = client.post("/api/videos/aaaaaaaaaa1/ignore", headers=auth())
    assert response.status_code == 200
    assert response.json()["status"] == "ignored"
    conn = _conn(client)
    try:
        job = conn.execute("SELECT state, error FROM job WHERE id = ?", (job_id,)).fetchone()
        assert job is not None
        assert job["state"] == "cancelled"
        assert job["error"] == "ignored by operator"
        event = conn.execute(
            "SELECT payload_json FROM event WHERE kind = 'video_ignored'"
        ).fetchone()
        assert event is not None
        assert json.loads(str(event["payload_json"]))["cancelled_jobs"] == 1
    finally:
        conn.close()


def test_ignore_is_422_while_downloading(client: TestClient) -> None:
    conn = _conn(client)
    try:
        conn.execute("UPDATE video SET status = 'downloading' WHERE video_id = 'aaaaaaaaaa1'")
        conn.commit()
    finally:
        conn.close()
    response = client.post("/api/videos/aaaaaaaaaa1/ignore", headers=auth())
    assert response.status_code == 422
    assert response.json()["detail"] == "video is downloading; cancel its job first"


def test_ignore_is_422_when_already_ignored_or_obtained(client: TestClient) -> None:
    conn = _conn(client)
    try:
        conn.execute("UPDATE video SET status = 'ignored' WHERE video_id = 'aaaaaaaaaa1'")
        conn.commit()
    finally:
        conn.close()
    response = client.post("/api/videos/aaaaaaaaaa1/ignore", headers=auth())
    assert response.status_code == 422
    assert response.json()["detail"] == "video is already ignored"
    for status_value in ("downloaded", "unlinked"):
        conn = _conn(client)
        try:
            conn.execute(
                "UPDATE video SET status = ?, path = '/musicvideos/a.mp4' "
                "WHERE video_id = 'aaaaaaaaaa1'",
                (status_value,),
            )
            conn.commit()
        finally:
            conn.close()
        response = client.post("/api/videos/aaaaaaaaaa1/ignore", headers=auth())
        assert response.status_code == 422
        assert response.json()["detail"] == "video is already obtained"


def test_unignore_returns_the_video_to_discovered(client: TestClient) -> None:
    conn = _conn(client)
    try:
        conn.execute(
            "UPDATE video SET status = 'ignored', ignored_at = ?, error_class = 'removed' "
            "WHERE video_id = 'aaaaaaaaaa1'",
            (NOW,),
        )
        conn.commit()
    finally:
        conn.close()
    response = client.post("/api/videos/aaaaaaaaaa1/unignore", headers=auth())
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "discovered"
    assert body["ignored_at"] is None
    assert body["error_class"] == "removed"
    conn = _conn(client)
    try:
        event = conn.execute(
            "SELECT payload_json FROM event WHERE kind = 'video_unignored'"
        ).fetchone()
        assert event is not None
        payload = json.loads(str(event["payload_json"]))
        assert payload["previous_status"] == "ignored"
        assert payload["error_class"] == "removed"
    finally:
        conn.close()


def test_unignore_is_422_for_other_statuses(client: TestClient) -> None:
    response = client.post("/api/videos/aaaaaaaaaa1/unignore", headers=auth())
    assert response.status_code == 422
    assert "only ignored videos can be unignored" in response.json()["detail"]


def test_videos_list_accepts_status_ignored(client: TestClient) -> None:
    conn = _conn(client)
    try:
        conn.execute("UPDATE video SET status = 'ignored' WHERE video_id = 'aaaaaaaaaa1'")
        conn.commit()
    finally:
        conn.close()
    response = client.get("/api/videos?status=ignored", headers=auth())
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert [video["video_id"] for video in body["videos"]] == ["aaaaaaaaaa1"]
    assert client.get("/api/videos?status=bogus", headers=auth()).status_code == 422


def test_retry_ignore_unignore_require_the_api_key(client: TestClient) -> None:
    for action in ("retry", "ignore", "unignore"):
        assert client.post(f"/api/videos/aaaaaaaaaa1/{action}").status_code == 401


def test_bogus_video_id_is_404(client: TestClient) -> None:
    for action in ("retry", "ignore", "unignore"):
        response = client.post(f"/api/videos/no-such-video/{action}", headers=auth())
        assert response.status_code == 404


def test_video_payload_exposes_content_class(client: TestClient) -> None:
    body = client.get("/api/videos", headers=auth()).json()
    by_id = {video["video_id"]: video for video in body["videos"]}
    assert by_id["aaaaaaaaaa1"]["content_class"] is None
    assert by_id["aaaaaaaaaa2"]["content_class"] == "official_lyric"
    assert client.get("/api/videos/aaaaaaaaaa1", headers=auth()).json()["content_class"] is None
    single = client.get("/api/videos/aaaaaaaaaa2", headers=auth()).json()
    assert single["content_class"] == "official_lyric"


def _download_job(client: TestClient, state: str) -> int:
    """One download job for the first video; ``failed`` means waiting to retry."""
    conn = _conn(client)
    try:
        job_id = worker.enqueue(conn, "download", {"video_id": "aaaaaaaaaa1"})
        if state == "failed":
            conn.execute(
                "UPDATE job SET state = 'failed', attempts = 1, max_attempts = 3, "
                "next_attempt_at = '2099-01-01T00:00:00Z' WHERE id = ?",
                (job_id,),
            )
        conn.commit()
    finally:
        conn.close()
    return job_id


def _job_rows(client: TestClient) -> list[sqlite3.Row]:
    conn = _conn(client)
    try:
        return conn.execute("SELECT * FROM job WHERE type = 'download' ORDER BY id").fetchall()
    finally:
        conn.close()


@pytest.mark.parametrize("state", ["queued", "failed"])
def test_reject_cancels_a_pending_download_job(client: TestClient, state: str) -> None:
    job_id = _download_job(client, state)
    response = client.post("/api/videos/aaaaaaaaaa1/reject", headers=auth())
    assert response.status_code == 200
    assert response.json()["status"] == "rejected"
    [job] = _job_rows(client)
    assert (job["id"], job["state"], job["error"]) == (job_id, "cancelled", "rejected by operator")
    conn = _conn(client)
    try:
        event = conn.execute(
            "SELECT payload_json FROM event WHERE kind = 'video_rejected'"
        ).fetchone()
    finally:
        conn.close()
    assert json.loads(str(event["payload_json"]))["cancelled_jobs"] == 1


def test_ignore_cancels_a_job_waiting_to_retry(client: TestClient) -> None:
    _download_job(client, "failed")
    response = client.post("/api/videos/aaaaaaaaaa1/ignore", headers=auth())
    assert response.status_code == 200
    [job] = _job_rows(client)
    assert job["state"] == "cancelled"
    assert job["next_attempt_at"] is None


def test_retry_reuses_a_job_waiting_to_retry(client: TestClient) -> None:
    job_id = _download_job(client, "failed")
    conn = _conn(client)
    try:
        conn.execute("UPDATE video SET status = 'failed' WHERE video_id = 'aaaaaaaaaa1'")
        conn.commit()
    finally:
        conn.close()
    response = client.post("/api/videos/aaaaaaaaaa1/retry", headers=auth())
    assert response.status_code == 200
    assert response.json()["job_id"] == job_id
    assert response.json()["job_created"] is False
    [job] = _job_rows(client)
    assert job["state"] == "queued"
    assert job["next_attempt_at"] is None


def test_each_request_opens_and_closes_its_own_connection(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[sqlite3.Connection] = []
    original = db.connect

    def recording(db_path: Path) -> sqlite3.Connection:
        conn = original(db_path)
        opened.append(conn)
        return conn

    monkeypatch.setattr(db, "connect", recording)
    assert client.get("/ui/library").status_code == 200
    assert client.get("/api/videos", headers=auth()).status_code == 200
    assert client.get("/api/videos").status_code == 401
    assert client.get("/api/health").json()["db"] == "ok"
    assert len(opened) == 2
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


@pytest.mark.parametrize(
    ("action", "body", "status_before"),
    [
        ("approve", None, "discovered"),
        ("relink", {"track_ref_id": 101}, "discovered"),
        ("ignore", None, "discovered"),
        ("unignore", None, "ignored"),
        ("retry", None, "failed"),
    ],
)
def test_a_failing_action_changes_nothing(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    body: dict[str, int] | None,
    status_before: str,
) -> None:
    def snapshot() -> list[list[tuple[object, ...]]]:
        conn = _conn(client)
        try:
            return [
                [tuple(row) for row in conn.execute(f"SELECT * FROM {table}")]
                for table in ("video", "candidate", "job", "event")
            ]
        finally:
            conn.close()

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("event write failed")

    conn = _conn(client)
    try:
        conn.execute("UPDATE video SET status = ? WHERE video_id = 'aaaaaaaaaa1'", (status_before,))
    finally:
        conn.close()
    before = snapshot()
    monkeypatch.setattr(routes_videos, "record_event", boom)
    with pytest.raises(RuntimeError, match="event write failed"):
        client.post(f"/api/videos/aaaaaaaaaa1/{action}", headers=auth(), json=body)
    assert snapshot() == before


def test_no_ui_handler_runs_on_the_event_loop() -> None:
    on_loop = [
        route.path
        for route in ui_routes.router.routes
        if isinstance(route, APIRoute) and inspect.iscoroutinefunction(route.endpoint)
    ]
    assert on_loop == []


def test_channel_form_probes_off_the_event_loop(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel_id = "UC" + "a" * 22
    on_loop: list[bool] = []

    class Probe:
        def resolve(self, url: str) -> channels.ProbeResolution:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                on_loop.append(False)
            else:
                on_loop.append(True)
            return channels.ProbeResolution(channel_id=channel_id, completed=True)

    monkeypatch.setattr(channels, "build_probe", lambda settings: Probe())
    response = client.post(
        "/ui/artists/1/channels",
        data={"channel": "https://www.youtube.com/@artistone", "role": "vevo"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert on_loop == [False]
    listed = client.get("/api/artists/1/channels", headers=auth()).json()["channels"]
    assert [(row["channel_id"], row["role"]) for row in listed] == [(channel_id, "vevo")]
