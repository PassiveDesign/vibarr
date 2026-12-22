"""Queue API + worker claim tests: pause/resume, retry grants one attempt, cancel, jobs UI."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from m3_fixtures import connect, m3_settings, seed_library

from vibarr import db, download, scheduler, worker
from vibarr.api import routes_queue
from vibarr.api.app import create_app
from vibarr.config import Settings

API_KEY = "test-api-key"
NOW = "2026-12-10T00:00:00Z"


def seed(conn: sqlite3.Connection, settings: Settings) -> None:
    seed_library(conn, settings, video_id="aaaaaaaaaa1", song_title="Song One")
    seed_library(
        conn,
        settings,
        video_id="aaaaaaaaaa2",
        song_title="Song Two",
        track_filename="Artist One - Album One - 02 - Song Two.flac",
    )


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:

    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed(conn, settings)
    conn.close()
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def auth() -> dict[str, str]:
    return {"X-Api-Key": API_KEY}


def db_conn(client: TestClient) -> sqlite3.Connection:
    return db.connect(Path(client.app.state.settings.db_path))


def test_queue_requires_the_api_key(client: TestClient) -> None:
    assert client.get("/api/queue").status_code == 401
    assert client.get("/api/queue", headers={"X-Api-Key": "nope"}).status_code == 401
    assert client.get("/api/queue", headers=auth()).status_code == 200


def test_sweep_endpoint_enqueues_approved_videos(client: TestClient) -> None:
    response = client.post("/api/queue/sweep", headers=auth(), json={})
    assert response.status_code == 200
    body = response.json()
    assert body["queued"] == 2
    assert len(body["job_ids"]) == 2

    queue_body = client.get("/api/queue", headers=auth()).json()
    assert queue_body["total"] == 2
    assert {job["state"] for job in queue_body["jobs"]} == {"queued"}
    assert {job["payload"]["video_id"] for job in queue_body["jobs"]} == {
        "aaaaaaaaaa1",
        "aaaaaaaaaa2",
    }
    assert queue_body["paused"] is False
    assert queue_body["concurrency"] == 2


def test_sweep_endpoint_can_scope_to_one_artist(client: TestClient) -> None:
    conn = db_conn(client)
    try:
        conn.execute(
            "INSERT INTO artist (id, name, enabled, created_at, updated_at) "
            "VALUES (2, 'Artist Two', 1, ?, ?)",
            (NOW, NOW),
        )
        conn.commit()
    finally:
        conn.close()
    response = client.post("/api/queue/sweep", headers=auth(), json={"artist_id": 1})
    assert response.status_code == 200
    assert response.json()["queued"] == 2


def test_pause_and_resume_are_visible_and_audited(client: TestClient) -> None:
    assert client.post("/api/queue/pause", headers=auth()).json() == {"paused": True}
    assert client.get("/api/queue", headers=auth()).json()["paused"] is True
    assert client.post("/api/queue/resume", headers=auth()).json() == {"paused": False}
    assert client.get("/api/queue", headers=auth()).json()["paused"] is False

    conn = db_conn(client)
    try:
        kinds = [row["kind"] for row in conn.execute("SELECT kind FROM event ORDER BY id")]
    finally:
        conn.close()
    assert "queue_paused" in kinds
    assert "queue_resumed" in kinds


def test_retry_grants_exactly_one_more_attempt(client: TestClient) -> None:
    conn = db_conn(client)
    try:
        job_id = worker.enqueue(conn, "download", {"video_id": "aaaaaaaaaa1"})
        conn.execute(
            "UPDATE job SET state = 'failed', attempts = 3, max_attempts = 3, error = 'boom', "
            "next_attempt_at = ? WHERE id = ?",
            (NOW, job_id),
        )
        conn.execute("UPDATE video SET status = 'failed' WHERE video_id = 'aaaaaaaaaa1'")
        conn.commit()
    finally:
        conn.close()

    response = client.post(f"/api/queue/{job_id}/retry", headers=auth())
    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "queued"
    assert body["attempts"] == 3
    assert body["max_attempts"] == 4
    assert body["error"] is None

    conn = db_conn(client)
    try:
        status = conn.execute("SELECT status FROM video WHERE video_id = 'aaaaaaaaaa1'").fetchone()[
            "status"
        ]
        event = conn.execute("SELECT payload_json FROM event WHERE kind = 'job_retried'").fetchone()
    finally:
        conn.close()
    assert status == "queued"
    assert json.loads(str(event["payload_json"]))["max_attempts"] == 4


def test_retry_rejects_a_job_that_is_not_failed(client: TestClient) -> None:
    conn = db_conn(client)
    try:
        job_id = worker.enqueue(conn, "download", {"video_id": "aaaaaaaaaa1"})
        conn.commit()
    finally:
        conn.close()
    assert client.post(f"/api/queue/{job_id}/retry", headers=auth()).status_code == 422
    assert client.post("/api/queue/9999/retry", headers=auth()).status_code == 404


def test_cancel_a_queued_job_flips_it_and_requeues_the_video(client: TestClient) -> None:
    client.post("/api/queue/sweep", headers=auth(), json={})
    job = client.get("/api/queue", headers=auth()).json()["jobs"][0]
    response = client.post(f"/api/queue/{job['id']}/cancel", headers=auth())
    assert response.status_code == 200
    assert response.json()["state"] == "cancelled"

    conn = db_conn(client)
    try:
        status = conn.execute(
            "SELECT status FROM video WHERE video_id = ?", (job["payload"]["video_id"],)
        ).fetchone()["status"]
        event = conn.execute(
            "SELECT payload_json FROM event WHERE kind = 'job_cancelled'"
        ).fetchone()
    finally:
        conn.close()
    assert status == "discovered"
    assert json.loads(str(event["payload_json"]))["previous_state"] == "queued"


def test_cancel_a_running_job_terminates_its_subprocess(client: TestClient) -> None:
    conn = db_conn(client)
    try:
        job_id = worker.enqueue(conn, "download", {"video_id": "aaaaaaaaaa1"})
        conn.execute("UPDATE job SET state = 'running', attempts = 1 WHERE id = ?", (job_id,))
        conn.execute("UPDATE video SET status = 'downloading' WHERE video_id = 'aaaaaaaaaa1'")
        conn.commit()
    finally:
        conn.close()
    response = client.post(f"/api/queue/{job_id}/cancel", headers=auth())
    assert response.status_code == 200
    assert response.json()["state"] == "cancelled"


def test_jobs_page_renders_the_queue(client: TestClient) -> None:
    client.post("/api/queue/sweep", headers=auth(), json={})
    page = client.get("/ui/jobs")
    assert page.status_code == 200
    assert "Download queue" in page.text
    assert "aaaaaaaaaa1" in page.text
    assert "Check now" in page.text


def test_claim_next_honours_attempts_and_type_filters(tmp_path: Path) -> None:

    settings = m3_settings(tmp_path)
    conn = connect(settings)
    try:
        drained = worker.enqueue(conn, "discover")
        conn.execute(
            "UPDATE job SET state = 'failed', attempts = 3, max_attempts = 3 WHERE id = ?",
            (drained,),
        )
        download_job = worker.enqueue(conn, "download", {"video_id": "aaaaaaaaaa1"})
        conn.commit()

        claimed = worker.claim_next(conn, types=worker.WORKER_JOB_TYPES)
        assert claimed is None, "an exhausted job must never be claimed again"
        claimed_download = worker.claim_next(conn, types=("download",))
        assert claimed_download is not None
        assert int(claimed_download["id"]) == download_job
        assert int(claimed_download["attempts"]) == 1
    finally:
        conn.close()


def test_worker_never_claims_download_jobs(tmp_path: Path) -> None:

    settings = m3_settings(tmp_path)
    conn = connect(settings)
    try:
        worker.enqueue(conn, "download", {"video_id": "aaaaaaaaaa1"})
        conn.commit()
        assert worker.claim_next(conn, types=worker.WORKER_JOB_TYPES) is None
    finally:
        conn.close()


def test_cancelling_a_failed_videos_job_keeps_it_failed(client: TestClient) -> None:
    conn = db_conn(client)
    try:
        job_id = worker.enqueue(conn, "download", {"video_id": "aaaaaaaaaa1"})
        conn.execute(
            "UPDATE job SET state = 'failed', attempts = 1, max_attempts = 3 WHERE id = ?",
            (job_id,),
        )
        conn.execute(
            "UPDATE video SET status = 'failed', error_class = 'removed' "
            "WHERE video_id = 'aaaaaaaaaa1'"
        )
        conn.commit()
    finally:
        conn.close()
    response = client.post(f"/api/queue/{job_id}/cancel", headers=auth())
    assert response.status_code == 200
    assert response.json()["state"] == "cancelled"
    conn = db_conn(client)
    try:
        row = conn.execute(
            "SELECT status, error_class FROM video WHERE video_id = 'aaaaaaaaaa1'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row["status"] == "failed"
    assert row["error_class"] == "removed"


def test_queue_retry_of_a_failed_job_clears_the_failure_fields(client: TestClient) -> None:
    conn = db_conn(client)
    try:
        conn.execute(
            "UPDATE video SET status = 'failed', decision = NULL, error_class = 'removed', "
            "error_message = 'gone', failed_at = ?, failure_count = 2 "
            "WHERE video_id = 'aaaaaaaaaa1'",
            (NOW,),
        )
        job_id = worker.enqueue(conn, "download", {"video_id": "aaaaaaaaaa1"})
        conn.execute(
            "UPDATE job SET state = 'dead', attempts = 3, max_attempts = 3, error = 'removed' "
            "WHERE id = ?",
            (job_id,),
        )
        conn.commit()
    finally:
        conn.close()
    response = client.post(f"/api/queue/{job_id}/retry", headers=auth())
    assert response.status_code == 200
    assert response.json()["state"] == "queued"
    conn = db_conn(client)
    try:
        row = conn.execute(
            "SELECT status, decision, error_class, error_message, failed_at FROM video "
            "WHERE video_id = 'aaaaaaaaaa1'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row["status"] == "queued"
    assert row["decision"] == "approved"
    assert row["error_class"] is None
    assert row["error_message"] is None
    assert row["failed_at"] is None


def test_check_now_sweep_and_retry_enqueue_official_videos_at_priority_10(
    client: TestClient,
) -> None:
    conn = db_conn(client)
    try:
        conn.execute(
            "UPDATE video SET content_class = 'official_music_video' WHERE video_id = 'aaaaaaaaaa2'"
        )
        conn.commit()
    finally:
        conn.close()

    def latest_priorities() -> dict[str, int]:
        conn_local = db_conn(client)
        try:
            rows = conn_local.execute(
                "SELECT payload_json, priority FROM job WHERE type = 'download' ORDER BY id"
            ).fetchall()
        finally:
            conn_local.close()
        latest: dict[str, int] = {}
        for row in rows:
            video_id = str(json.loads(str(row["payload_json"]))["video_id"])
            latest[video_id] = int(row["priority"])
        return latest

    def reset() -> None:
        conn_local = db_conn(client)
        try:
            conn_local.execute("UPDATE job SET state = 'cancelled' WHERE type = 'download'")
            conn_local.execute(
                "UPDATE video SET status = 'discovered' "
                "WHERE video_id IN ('aaaaaaaaaa1', 'aaaaaaaaaa2')"
            )
            conn_local.commit()
        finally:
            conn_local.close()

    assert client.post("/api/queue/sweep", headers=auth(), json={}).status_code == 200
    assert latest_priorities() == {"aaaaaaaaaa1": 0, "aaaaaaaaaa2": 10}

    reset()
    assert scheduler.enqueue_sweep(client.app.state.settings) == 2
    assert latest_priorities() == {"aaaaaaaaaa1": 0, "aaaaaaaaaa2": 10}

    reset()
    conn = db_conn(client)
    try:
        conn.execute(
            "UPDATE video SET status = 'failed' WHERE video_id IN ('aaaaaaaaaa1', 'aaaaaaaaaa2')"
        )
        conn.commit()
    finally:
        conn.close()
    for video_id in ("aaaaaaaaaa1", "aaaaaaaaaa2"):
        response = client.post(f"/api/videos/{video_id}/retry", headers=auth())
        assert response.status_code == 200
    assert latest_priorities() == {"aaaaaaaaaa1": 0, "aaaaaaaaaa2": 10}


@pytest.mark.parametrize("via", ["video", "job"])
def test_retry_removes_the_archive_entry_and_refetches(client: TestClient, via: str) -> None:
    settings: Settings = client.app.state.settings
    settings.config_dir.mkdir(parents=True, exist_ok=True)
    settings.archive_path.write_text("youtube aaaaaaaaaa1\nyoutube aaaaaaaaaa2\n", encoding="utf-8")
    conn = db_conn(client)
    try:
        conn.execute("UPDATE video SET status = 'failed' WHERE video_id = 'aaaaaaaaaa1'")
        url = "/api/videos/aaaaaaaaaa1/retry"
        if via == "job":
            job_id = worker.enqueue(conn, "download", {"video_id": "aaaaaaaaaa1"})
            conn.execute("UPDATE job SET state = 'dead', attempts = 1 WHERE id = ?", (job_id,))
            url = f"/api/queue/{job_id}/retry"
        conn.commit()

        assert client.post(url, headers=auth()).status_code == 200

        assert settings.archive_path.read_text(encoding="utf-8") == "youtube aaaaaaaaaa2\n"
        event = conn.execute(
            "SELECT payload_json FROM event WHERE kind = ?", (f"{via}_retried",)
        ).fetchone()
        assert json.loads(str(event["payload_json"]))["archive_removed"] is True

        [(claimed_id, video_id)] = download._claimed_download_jobs(conn, 1)
        outcome = download._run_claimed_job(
            settings, claimed_id, video_id, adapter=None, ffmpeg_runner=None, imvdb_adapter=None
        )
        assert outcome.outcome == "new"
        row = conn.execute("SELECT status FROM video WHERE video_id = ?", (video_id,)).fetchone()
        assert row["status"] == "downloaded"
    finally:
        conn.close()


def test_jobs_page_shows_why_the_queue_is_paused(client: TestClient) -> None:
    conn = db_conn(client)
    try:
        download.pause_queue(conn, actor="system", reason="bot_check")
        conn.commit()
    finally:
        conn.close()
    assert "(bot_check)" in client.get("/ui/jobs").text

    origin = {"Origin": "http://testserver"}
    assert client.post("/ui/jobs/resume", headers=origin).status_code == 200
    page = client.post("/ui/jobs/pause", headers=origin)
    assert page.status_code == 200
    assert '<span class="warn">paused</span>' in page.text
    assert "(bot_check)" not in page.text


@pytest.mark.parametrize(("action", "state"), [("retry", "failed"), ("cancel", "queued")])
def test_a_failing_job_action_changes_nothing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, action: str, state: str
) -> None:
    def snapshot() -> list[list[tuple[object, ...]]]:
        conn = db_conn(client)
        try:
            return [
                [tuple(row) for row in conn.execute(f"SELECT * FROM {table}")]
                for table in ("job", "video", "event")
            ]
        finally:
            conn.close()

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("event write failed")

    conn = db_conn(client)
    try:
        job_id = worker.enqueue(conn, "download", {"video_id": "aaaaaaaaaa1"})
        conn.execute("UPDATE job SET state = ? WHERE id = ?", (state, job_id))
        conn.execute("UPDATE video SET status = ? WHERE video_id = 'aaaaaaaaaa1'", (state,))
    finally:
        conn.close()
    before = snapshot()
    monkeypatch.setattr(routes_queue, "_event", boom)
    with pytest.raises(RuntimeError, match="event write failed"):
        client.post(f"/api/queue/{job_id}/{action}", headers=auth())
    assert snapshot() == before
