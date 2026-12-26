"""APScheduler wiring: the six-hour artist refresh.

One interval job is registered with a stable id and ``replace_existing=True``, so restarting
the service never stacks duplicate refreshes.  The job only *enqueues* a ``sync_artists``
row; the worker executes it, which keeps the scheduler thread free of network calls and
gives every refresh a ``job_id`` in the structured logs.
"""

from __future__ import annotations

import logging
import sqlite3

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from vibarr import db, download, worker
from vibarr.config import Settings
from vibarr.log import job_context

logger = logging.getLogger("vibarr.scheduler")

REFRESH_JOB_ID = "six_hour_artist_refresh"
REFRESH_INTERVAL_HOURS = 6
SWEEP_JOB_ID = "nightly_download_sweep"


def refresh_configured(settings: Settings) -> bool:
    """True when at least one artist source is usable."""
    if settings.artist_source in {"lidarr", "both"}:
        return bool(settings.lidarr_url and settings.lidarr_api_key)
    return bool(settings.plex_url and settings.plex_token)


def request_refresh(settings: Settings) -> int | None:
    """Enqueue one refresh unless one is already pending; returns the new job id.

    Running jobs belong to a live worker and are left alone; recovery of jobs a dead process
    left ``running`` happens only at startup.
    """
    conn: sqlite3.Connection = db.connect(settings.db_path)
    try:
        job_id = worker.enqueue_if_absent(conn, "sync_artists")
    finally:
        conn.close()
    if job_id is None:
        logger.info(
            "artist refresh already queued",
            extra={"event": "refresh_skipped", "scheduler_job": REFRESH_JOB_ID},
        )
        return None
    with job_context(str(job_id)):
        logger.info(
            "artist refresh enqueued",
            extra={"event": "refresh_enqueued", "scheduler_job": REFRESH_JOB_ID},
        )
    return job_id


class ArtistRefreshScheduler:
    """Owns the process-wide APScheduler instance."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._scheduler: BackgroundScheduler | None = None

    def start(self) -> None:
        """Register the interval job (idempotently) and start the scheduler."""
        scheduler = BackgroundScheduler(timezone=self._settings.timezone)
        scheduler.add_job(
            self._tick,
            trigger=IntervalTrigger(hours=REFRESH_INTERVAL_HOURS),
            id=REFRESH_JOB_ID,
            name="Six-hour artist refresh",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        scheduler.start()
        self._scheduler = scheduler
        logger.info(
            "scheduler started",
            extra={
                "event": "scheduler_started",
                "scheduler_job": REFRESH_JOB_ID,
                "interval_hours": REFRESH_INTERVAL_HOURS,
            },
        )

    def _tick(self) -> None:
        request_refresh(self._settings)

    def shutdown(self) -> None:
        """Stop the scheduler without waiting for a running tick."""
        if self._scheduler is not None:
            self._scheduler.shutdown(wait=False)
            self._scheduler = None


def enqueue_sweep(settings: Settings) -> int:
    """Enqueue every approved-but-unplaced video as a ``download`` job; returns the count."""
    conn = db.connect(settings.db_path)
    try:
        videos = download.downloadable_videos(conn)
        job_ids = download.enqueue_download_jobs(conn, videos)
    finally:
        conn.close()
    logger.info(
        "nightly sweep enqueued",
        extra={"event": "sweep_enqueued", "scheduler_job": SWEEP_JOB_ID, "jobs": len(job_ids)},
    )
    return len(job_ids)


class NightlySweepScheduler:
    """Registers the nightly download sweep (``VIBARR_SWEEP_CRON``, default 03:30)."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._scheduler: BackgroundScheduler | None = None

    def start(self) -> None:
        """Register the cron job (idempotently) and start the scheduler."""
        scheduler = BackgroundScheduler(timezone=self._settings.timezone)
        scheduler.add_job(
            self._tick,
            trigger=self._trigger(self._settings),
            id=SWEEP_JOB_ID,
            name="Nightly download sweep",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        scheduler.start()
        self._scheduler = scheduler
        logger.info(
            "sweep scheduler started",
            extra={
                "event": "scheduler_started",
                "scheduler_job": SWEEP_JOB_ID,
                "sweep_cron": self._settings.sweep_cron,
            },
        )

    def _trigger(self, settings: Settings) -> CronTrigger:
        return CronTrigger.from_crontab(settings.sweep_cron, timezone=settings.timezone)

    def apply(self, settings: Settings) -> None:
        """Use changed settings; the sweep moves to the new schedule at once."""
        moved = settings.sweep_cron != self._settings.sweep_cron
        self._settings = settings
        if moved and self._scheduler is not None:
            self._scheduler.reschedule_job(SWEEP_JOB_ID, trigger=self._trigger(settings))

    def _tick(self) -> None:
        enqueue_sweep(self._settings)

    def shutdown(self) -> None:
        """Stop the scheduler without waiting for a running tick."""
        if self._scheduler is not None:
            self._scheduler.shutdown(wait=False)
            self._scheduler = None
