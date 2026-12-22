"""Scheduler tests: the six-hour refresh tick."""

from __future__ import annotations

from vibarr import db, scheduler, worker
from vibarr.config import Settings


def test_refresh_tick_leaves_running_jobs_alone(settings: Settings) -> None:
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    try:
        running = [
            worker.enqueue(conn, "download", {"video_id": "aaaaaaaaaa1"}),
            worker.enqueue(conn, "discover"),
        ]
        conn.execute("UPDATE job SET state = 'running'")
        conn.commit()

        job_id = scheduler.request_refresh(settings)

        states = {
            int(row["id"]): (str(row["type"]), str(row["state"]))
            for row in conn.execute("SELECT id, type, state FROM job")
        }
    finally:
        conn.close()
    assert [states[job][1] for job in running] == ["running", "running"]
    assert job_id is not None
    assert states[job_id] == ("sync_artists", "queued")
