"""Job-queue runner: ``queued`` → ``running`` → ``done | failed | dead``.

The worker is the single writer.  A failed attempt increments ``attempts`` and schedules
``next_attempt_at`` with jittered exponential backoff; once ``max_attempts`` is reached the
job is ``dead``.  At startup every ``running`` job is re-queued (the process that owned it
is gone).  Every job runs inside :func:`vibarr.log.job_context` so each JSON log line — and
every ``event`` row it writes — can be tied back to a ``job_id``.
"""

from __future__ import annotations

import json
import logging
import random
import sqlite3
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import cast

from vibarr import channels, db, discovery, sync
from vibarr.adapters.musicbrainz import MusicBrainzAdapter
from vibarr.config import Settings
from vibarr.log import job_context
from vibarr.models import JobType

logger = logging.getLogger("vibarr.worker")

Handler = Callable[[Settings, sqlite3.Connection, Mapping[str, object]], None]

MAX_BACKOFF_S = 300
POLL_INTERVAL_S = 5.0


def now_iso() -> str:
    """Current UTC time in the schema's ISO-8601 form."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def enqueue(
    conn: sqlite3.Connection,
    job_type: JobType,
    payload: Mapping[str, object] | None = None,
    *,
    priority: int = 0,
) -> int:
    """Insert a ``queued`` job and return its id."""
    payload_json = json.dumps(dict(payload or {}), ensure_ascii=False)
    cursor = conn.execute(
        "INSERT INTO job (type, payload_json, state, attempts, max_attempts, priority, "
        "created_at, updated_at) VALUES (?, ?, 'queued', 0, 3, ?, ?, ?)",
        (job_type, payload_json, priority, now_iso(), now_iso()),
    )
    return int(cursor.lastrowid or 0)


def enqueue_if_absent(conn: sqlite3.Connection, job_type: JobType) -> int | None:
    """Enqueue ``job_type`` unless an identical job is already queued or running."""
    row = conn.execute(
        "SELECT id FROM job WHERE type = ? AND state IN ('queued', 'running') LIMIT 1",
        (job_type,),
    ).fetchone()
    if row is not None:
        return None
    return enqueue(conn, job_type)


def requeue_running(conn: sqlite3.Connection) -> int:
    """Re-queue jobs left ``running`` by a previous process."""
    cursor = conn.execute(
        "UPDATE job SET state = 'queued', updated_at = ? WHERE state = 'running'",
        (now_iso(),),
    )
    return cursor.rowcount


def claim_next(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """Claim the highest-priority due job, marking it ``running``."""
    row = conn.execute(
        "SELECT * FROM job WHERE state = 'queued' "
        "OR (state = 'failed' AND next_attempt_at IS NOT NULL AND next_attempt_at <= ?) "
        "ORDER BY priority DESC, id ASC LIMIT 1",
        (now_iso(),),
    ).fetchone()
    if row is None:
        return None
    conn.execute(
        "UPDATE job SET state = 'running', attempts = attempts + 1, updated_at = ? WHERE id = ?",
        (now_iso(), int(row["id"])),
    )
    claimed = conn.execute("SELECT * FROM job WHERE id = ?", (int(row["id"]),)).fetchone()
    return cast(sqlite3.Row, claimed)


def complete_job(conn: sqlite3.Connection, job_id: int) -> None:
    """Mark a job ``done``."""
    conn.execute(
        "UPDATE job SET state = 'done', error = NULL, updated_at = ? WHERE id = ?",
        (now_iso(), job_id),
    )


def fail_job(conn: sqlite3.Connection, job_id: int, error: str) -> str:
    """Record a failed attempt; return the resulting state (``failed`` or ``dead``)."""
    row = conn.execute("SELECT attempts, max_attempts FROM job WHERE id = ?", (job_id,)).fetchone()
    attempts = int(row["attempts"]) if row is not None else 1
    max_attempts = int(row["max_attempts"]) if row is not None else 1
    if attempts >= max_attempts:
        conn.execute(
            "UPDATE job SET state = 'dead', error = ?, updated_at = ? WHERE id = ?",
            (error[:1000], now_iso(), job_id),
        )
        return "dead"
    delay = min(2.0**attempts, MAX_BACKOFF_S) * random.uniform(0.75, 1.25)
    next_attempt = (datetime.now(UTC) + timedelta(seconds=delay)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        "UPDATE job SET state = 'failed', error = ?, next_attempt_at = ?, updated_at = ? "
        "WHERE id = ?",
        (error[:1000], next_attempt, now_iso(), job_id),
    )
    return "failed"


def run_sync_artists(
    settings: Settings, conn: sqlite3.Connection, payload: Mapping[str, object]
) -> None:
    """Refresh artists/tracks, then seed channels for anyone still unresolved."""
    del payload
    lidarr = sync.build_lidarr(settings) if settings.artist_source in {"lidarr", "both"} else None
    report = sync.sync_all(settings, conn, lidarr=lidarr)
    links = sync.lidarr_link_index(lidarr) if lidarr is not None else {}
    resolution = channels.resolve_all(
        settings,
        conn,
        links_by_artist=links,
        mb_adapter=_musicbrainz(),
        probe=channels.build_probe(settings),
    )
    logger.info(
        "artist refresh finished",
        extra={"event": "refresh_finished", **report.as_dict(), **resolution.as_dict()},
    )


def run_sync_tracks(
    settings: Settings, conn: sqlite3.Connection, payload: Mapping[str, object]
) -> None:
    """Refresh one artist's tracks from Lidarr."""
    raw_artist_id = payload.get("artist_id")
    if not isinstance(raw_artist_id, int):
        raise ValueError("sync_tracks requires an integer artist_id")
    lidarr = sync.build_lidarr(settings)
    if lidarr is None:
        raise RuntimeError("VIBARR_LIDARR_URL / _API_KEY are not configured")
    sync.sync_artist_tracks(settings, conn, raw_artist_id, lidarr)


def run_resolve_channels(
    settings: Settings, conn: sqlite3.Connection, payload: Mapping[str, object]
) -> None:
    """Re-run channel resolution for every artist."""
    del payload
    lidarr = sync.build_lidarr(settings) if settings.artist_source in {"lidarr", "both"} else None
    links = sync.lidarr_link_index(lidarr) if lidarr is not None else {}
    channels.resolve_all(
        settings,
        conn,
        links_by_artist=links,
        mb_adapter=_musicbrainz(),
        probe=channels.build_probe(settings),
    )


def run_discover(
    settings: Settings, conn: sqlite3.Connection, payload: Mapping[str, object]
) -> None:
    """Run the M2 discovery + scoring sweep for the requested artists (or all eligible)."""
    raw_ids = payload.get("artist_ids")
    artist_ids: list[int] = []
    if isinstance(raw_ids, list):
        artist_ids = [int(value) for value in raw_ids if isinstance(value, int)]
    if not artist_ids:
        artist_ids = list(discovery.eligible_artist_ids(conn))
    report = discovery.discover_artists(settings, conn, artist_ids)
    summary = report.as_dict()
    summary.pop("per_artist", None)
    logger.info("discovery finished", extra={"event": "discovery_finished", **summary})


def _musicbrainz() -> MusicBrainzAdapter:
    from vibarr.adapters.base import HttpJsonTransport
    from vibarr.adapters.musicbrainz import MusicBrainzAdapter

    return MusicBrainzAdapter(HttpJsonTransport(timeout_s=30.0))


def default_handlers() -> dict[str, Handler]:
    """The job types this milestone can execute."""
    return {
        "sync_artists": run_sync_artists,
        "sync_tracks": run_sync_tracks,
        "resolve_channels": run_resolve_channels,
        "discover": run_discover,
    }


def run_once(
    settings: Settings,
    conn: sqlite3.Connection,
    handlers: Mapping[str, Handler] | None = None,
) -> int | None:
    """Claim and execute at most one job; return its id (or ``None``)."""
    row = claim_next(conn)
    if row is None:
        return None
    job_id = int(row["id"])
    job_type = str(row["type"])
    payload: Mapping[str, object] = {}
    try:
        decoded = json.loads(str(row["payload_json"]))
        if isinstance(decoded, dict):
            payload = decoded
    except ValueError:
        payload = {}
    handler = (handlers if handlers is not None else default_handlers()).get(job_type)
    with job_context(str(job_id)):
        logger.info("job started", extra={"event": "job_started", "job_type": job_type})
        try:
            if handler is None:
                raise RuntimeError(f"job type {job_type!r} is not implemented in this milestone")
            handler(settings, conn, payload)
        except Exception as exc:  # noqa: BLE001 - every failure must reach the job row
            state = fail_job(conn, job_id, f"{type(exc).__name__}: {exc}")
            logger.error(
                "job failed",
                extra={
                    "event": "job_failed",
                    "job_type": job_type,
                    "state": state,
                    "error_type": type(exc).__name__,
                },
            )
            return job_id
        complete_job(conn, job_id)
        logger.info("job finished", extra={"event": "job_done", "job_type": job_type})
    return job_id


class Worker(threading.Thread):
    """Background thread that drains the job queue with its own SQLite connection."""

    def __init__(
        self,
        settings: Settings,
        *,
        poll_interval_s: float = POLL_INTERVAL_S,
        handlers: Mapping[str, Handler] | None = None,
    ) -> None:
        super().__init__(name="vibarr-worker", daemon=True)
        self._settings = settings
        self._poll_interval_s = poll_interval_s
        self._handlers = handlers
        self._stop = threading.Event()
        self._conn: sqlite3.Connection | None = None

    def run(self) -> None:
        """Poll for jobs until :meth:`stop` is called."""
        self._conn = db.connect(self._settings.db_path)
        try:
            while not self._stop.is_set():
                try:
                    job_id = run_once(self._settings, self._conn, self._handlers)
                except Exception:  # noqa: BLE001 - the loop must survive a bad job
                    logger.exception("worker loop error", extra={"event": "worker_error"})
                    job_id = None
                if job_id is None:
                    self._stop.wait(self._poll_interval_s)
        finally:
            self._conn.close()

    def stop(self) -> None:
        """Ask the loop to exit and wait for the thread."""
        self._stop.set()
        if self.is_alive():
            self.join(timeout=10)
