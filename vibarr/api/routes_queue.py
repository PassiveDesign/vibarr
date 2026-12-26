"""Queue API: ``/api/queue`` plus pause / resume / retry / cancel and a check-now sweep.

The job table *is* the queue; these routes only move rows between its states, so the state a
client sees is the state the workers act on.  Every action writes an ``event`` row with the
actor, which is what makes "who paused the queue" answerable from the audit log.

The check-now endpoint (``POST /api/queue/sweep``) enqueues the approved videos of one artist
— or of every artist — as ``download`` jobs; the download pool picks them up at the
configured concurrency and pacing.  It never downloads inline in the request.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import cast, get_args

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict

from vibarr import db, download, storage, worker
from vibarr.adapters.ytdlp import terminate_active
from vibarr.api.deps import get_db, get_settings, require_api_key
from vibarr.api.routes_artists import JOB_STATES
from vibarr.config import Settings
from vibarr.models import JobType

logger = logging.getLogger("vibarr.api.queue")

router = APIRouter(prefix="/api")
PROTECTED = [Depends(require_api_key)]

_JOB_COLUMNS = (
    "id, type, state, payload_json, attempts, max_attempts, priority, next_attempt_at, "
    "log_path, error, created_at, updated_at"
)


class SweepRequest(BaseModel):
    """Body of the check-now action: one artist (``artist_id``) or all artists."""

    model_config = ConfigDict(extra="forbid")

    artist_id: int | None = None
    limit: int | None = None


def _payload(raw: object) -> dict[str, object]:
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        decoded = json.loads(raw)
    except ValueError:
        return {}
    return cast("dict[str, object]", decoded) if isinstance(decoded, dict) else {}


def job_payload(row: sqlite3.Row) -> dict[str, object]:
    """JSON shape of one queue row."""
    return {
        "id": int(row["id"]),
        "type": str(row["type"]),
        "state": str(row["state"]),
        "payload": _payload(row["payload_json"]),
        "attempts": int(row["attempts"]),
        "max_attempts": int(row["max_attempts"]),
        "priority": int(row["priority"]),
        "next_attempt_at": (
            str(row["next_attempt_at"]) if row["next_attempt_at"] is not None else None
        ),
        "log_path": str(row["log_path"]) if row["log_path"] is not None else None,
        "error": str(row["error"]) if row["error"] is not None else None,
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _job_row(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row:
    row = conn.execute(
        f"SELECT {_JOB_COLUMNS} FROM job WHERE id = ?",  # noqa: S608 - constant column list
        (job_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job not found")
    return cast(sqlite3.Row, row)


def _event(
    conn: sqlite3.Connection, kind: str, job_id: int | None, payload: dict[str, object]
) -> None:
    storage.record_event(
        conn, kind=kind, artist_id=None, video_id=None, payload={"job_id": job_id, **payload}
    )


def retry_job(
    conn: sqlite3.Connection, job_id: int, *, settings: Settings, actor: str = "user"
) -> dict[str, object]:
    """Re-queue a ``failed``/``dead`` job granting exactly one more attempt."""
    row = _job_row(conn, job_id)
    state = str(row["state"])
    if state not in {"failed", "dead"}:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"only failed or dead jobs can be retried (state is {state!r})",
        )
    attempts = int(row["attempts"])
    priority = int(row["priority"])
    payload = _payload(row["payload_json"])
    video_id = payload.get("video_id")
    # Before any database write: the pool can claim the job as soon as it is queued.
    archive_removed = False
    if str(row["type"]) == "download" and isinstance(video_id, str):
        archive_removed = download.remove_from_archive(settings.archive_path, video_id)
    if str(row["type"]) == "download" and isinstance(video_id, str):
        video_row = conn.execute(
            "SELECT content_class FROM video WHERE video_id = ?", (video_id,)
        ).fetchone()
        raw_class = video_row["content_class"] if video_row is not None else None
        content_class = raw_class if isinstance(raw_class, str) else None
        priority = download.download_job_priority(content_class)
    now = worker.now_iso()
    with db.transaction(conn):
        conn.execute(
            "UPDATE job SET state = 'queued', max_attempts = ?, priority = ?, error = NULL, "
            "next_attempt_at = ?, updated_at = ? WHERE id = ?",
            (attempts + 1, priority, now, now, job_id),
        )
        if isinstance(video_id, str):
            download.mark_retry_state(conn, video_id, actor=actor)
        _event(
            conn,
            "job_retried",
            job_id,
            {
                "actor": actor,
                "attempts": attempts,
                "max_attempts": attempts + 1,
                "archive_removed": archive_removed,
            },
        )
    return job_payload(_job_row(conn, job_id))


def cancel_job(conn: sqlite3.Connection, job_id: int, *, actor: str = "user") -> dict[str, object]:
    """Cancel a queued job, or terminate a running download's subprocess."""
    row = _job_row(conn, job_id)
    state = str(row["state"])
    if state not in {"queued", "running", "failed"}:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"cannot cancel a {state!r} job",
        )
    terminated = terminate_active(str(job_id)) if state == "running" else False
    with db.transaction(conn):
        conn.execute(
            "UPDATE job SET state = 'cancelled', error = ?, updated_at = ? WHERE id = ?",
            ("cancelled by operator", worker.now_iso(), job_id),
        )
        payload = _payload(row["payload_json"])
        video_id = payload.get("video_id")
        if isinstance(video_id, str):
            conn.execute(
                "UPDATE video SET status = 'discovered', updated_at = ? "
                "WHERE video_id = ? AND status IN ('queued', 'downloading')",
                (worker.now_iso(), video_id),
            )
        _event(
            conn,
            "job_cancelled",
            job_id,
            {"actor": actor, "previous_state": state, "subprocess_terminated": terminated},
        )
    return job_payload(_job_row(conn, job_id))


def queue_status(
    settings: Settings,
    conn: sqlite3.Connection,
    *,
    state: str | None = None,
    job_type: str = "download",
    limit: int = 100,
) -> dict[str, object]:
    """The jobs of one type (or ``all``) with the pause state and the download pace."""
    if job_type != "all" and job_type not in get_args(JobType):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"unknown job type {job_type!r}",
        )
    clauses: list[str] = []
    parameters: list[object] = []
    if job_type != "all":
        clauses.append("type = ?")
        parameters.append(job_type)
    type_where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    counts = {name: 0 for name in JOB_STATES}
    for row in conn.execute(
        f"SELECT state, COUNT(*) FROM job{type_where} GROUP BY state",  # noqa: S608
        tuple(parameters),
    ).fetchall():
        counts[str(row[0])] = int(row[1])
    if state is not None:
        clauses.append("state = ?")
        parameters.append(state)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    total_row = conn.execute(f"SELECT COUNT(*) FROM job{where}", tuple(parameters)).fetchone()
    rows = conn.execute(
        f"SELECT {_JOB_COLUMNS} FROM job{where} ORDER BY id DESC LIMIT ?",  # noqa: S608
        (*parameters, limit),
    ).fetchall()
    return {
        "total": int(total_row[0]) if total_row is not None else 0,
        "paused": download.paused(conn),
        "pause_reason": download.pause_reason(conn),
        "quiet_hours": str(settings.quiet_hours),
        "concurrency": int(settings.concurrency),
        "counts": counts,
        "downloads_last_hour": download.downloads_in_last_hour(conn),
        "max_downloads_per_hour": settings.max_downloads_per_hour,
        "jobs": [job_payload(row) for row in rows],
    }


@router.get("/queue", dependencies=PROTECTED)
def list_queue(
    request: Request,
    state_filter: str | None = Query(default=None, alias="state"),
    job_type: str = Query(default="download", alias="type"),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, object]:
    """Queued, running and recently finished jobs plus the global pause flag."""
    return queue_status(
        get_settings(request),
        get_db(request),
        state=state_filter,
        job_type=job_type,
        limit=limit,
    )


@router.post("/queue/pause", dependencies=PROTECTED)
def pause_queue(request: Request) -> dict[str, object]:
    """Stop the workers from taking new jobs; in-flight downloads continue."""
    conn = get_db(request)
    download.pause_queue(conn, actor="user")
    conn.commit()
    return {"paused": True}


@router.post("/queue/resume", dependencies=PROTECTED)
def resume_queue(request: Request) -> dict[str, object]:
    """Clear the pause flag so the workers take jobs again."""
    conn = get_db(request)
    download.resume_queue(conn, actor="user")
    conn.commit()
    return {"paused": False}


@router.post("/queue/{job_id}/retry", dependencies=PROTECTED)
def retry_queue_job(request: Request, job_id: int) -> dict[str, object]:
    """Re-queue one failed/dead job with exactly one more attempt."""
    return retry_job(get_db(request), job_id, settings=get_settings(request), actor="user")


@router.post("/queue/{job_id}/cancel", dependencies=PROTECTED)
def cancel_queue_job(request: Request, job_id: int) -> dict[str, object]:
    """Cancel one queued job or terminate its running download."""
    return cancel_job(get_db(request), job_id, actor="user")


@router.post("/queue/sweep", dependencies=PROTECTED)
def queue_sweep(request: Request, body: SweepRequest | None = None) -> dict[str, object]:
    """Per-artist "check now": enqueue that artist's approved videos for download."""
    payload = body or SweepRequest()
    conn = get_db(request)
    settings = request.app.state.settings
    artist_ids = [payload.artist_id] if payload.artist_id is not None else None
    videos = download.downloadable_videos(conn, artist_ids=artist_ids, limit=payload.limit)
    job_ids = download.enqueue_download_jobs(conn, videos)
    _event(
        conn,
        "sweep_enqueued",
        None,
        {"actor": "user", "artist_id": payload.artist_id, "jobs": len(job_ids)},
    )
    conn.commit()
    logger.info(
        "check-now sweep enqueued",
        extra={
            "event": "sweep_enqueued",
            "artist_id": payload.artist_id,
            "jobs": len(job_ids),
            "concurrency": settings.concurrency,
        },
    )
    return {"queued": len(job_ids), "job_ids": job_ids}
