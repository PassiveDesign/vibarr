"""``/metrics`` — Prometheus text exposition with real counters (plan §M4.3).

Everything is read from the local SQLite database: video and candidate statuses, download
results by outcome class, the queue depth and the last successful sweep.  Nothing here
leaves the host — there is no push, no external collector and no telemetry (a non-goal);
the endpoint exists so an operator's own scraper can pull from it on the LAN.

Series (all integers; the only labels are statuses and error classes, which are a fixed and
documented vocabulary — never an artist name or a path):

``vibarr_up`` · ``vibarr_artists_total`` · ``vibarr_videos_total{status}`` ·
``vibarr_candidates_total{status}`` · ``vibarr_downloads_total`` ·
``vibarr_download_failures_total{error_class}`` · ``vibarr_queue_depth`` ·
``vibarr_plex_refresh_total`` · ``vibarr_plex_refresh_failures_total`` ·
``vibarr_jobs_total{state}`` · ``vibarr_last_successful_sweep_timestamp_seconds``
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request
from fastapi.responses import PlainTextResponse

from vibarr.api.deps import get_db, require_api_key

router = APIRouter()

#: Status vocabularies, so a zero still produces a series (stable dashboards).
VIDEO_STATUSES: tuple[str, ...] = (
    "discovered",
    "queued",
    "downloading",
    "downloaded",
    "unlinked",
    "failed",
    "skipped",
    "rejected",
    "ignored",
)
CANDIDATE_STATUSES: tuple[str, ...] = ("pending", "auto", "approved", "rejected")
JOB_STATES: tuple[str, ...] = ("queued", "running", "done", "failed", "cancelled", "dead")
#: Failure classes from the download engine (plan §M3.3) plus the catch-all.
ERROR_CLASSES: tuple[str, ...] = (
    "bot_check",
    "geo_blocked",
    "members_only",
    "removed",
    "age_gated",
    "no_stream",
    "target_conflict",
    "unknown",
)


def _counts(conn: sqlite3.Connection, sql: str) -> dict[str, int]:
    return {str(row[0]): int(row[1]) for row in conn.execute(sql).fetchall()}


def _iso_to_epoch(raw: object) -> float | None:
    if not isinstance(raw, str) or not raw:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=UTC).timestamp()
        except ValueError:
            continue
    return None


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _line(metric: str, value: float, labels: dict[str, str] | None = None) -> str:
    rendered_value = str(int(value)) if float(value).is_integer() else f"{value:g}"
    if not labels:
        return f"{metric} {rendered_value}"
    rendered = ",".join(f'{key}="{_escape(val)}"' for key, val in labels.items())
    return f"{metric}{{{rendered}}} {rendered_value}"


def _plex_counts(conn: sqlite3.Connection) -> tuple[int, int]:
    """Successful and failed Plex refresh events (the audit rows the UI reads)."""
    ok = failed = 0
    rows = conn.execute(
        "SELECT payload_json FROM event WHERE kind = 'plex_refresh' ORDER BY id DESC LIMIT 5000"
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(str(row["payload_json"]))
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("error") is None:
            ok += 1
        else:
            failed += 1
    return ok, failed


def render(conn: sqlite3.Connection) -> str:
    """Build the exposition body from the database."""
    artists = conn.execute("SELECT COUNT(*) FROM artist").fetchone()[0]
    video_totals = _counts(conn, "SELECT status, COUNT(*) FROM video GROUP BY status")
    candidate_totals = _counts(conn, "SELECT status, COUNT(*) FROM candidate GROUP BY status")
    job_totals = _counts(conn, "SELECT state, COUNT(*) FROM job GROUP BY state")
    error_totals = _counts(
        conn,
        "SELECT COALESCE(error_class, 'unknown'), COUNT(*) FROM video "
        "WHERE status = 'failed' GROUP BY COALESCE(error_class, 'unknown')",
    )
    downloads = conn.execute(
        "SELECT COUNT(*) FROM video WHERE downloaded_at IS NOT NULL "
        "OR status IN ('downloaded', 'unlinked')"
    ).fetchone()[0]
    queue_depth = conn.execute(
        "SELECT COUNT(*) FROM job WHERE state IN ('queued', 'failed', 'running')"
    ).fetchone()[0]
    plex_ok, plex_failed = _plex_counts(conn)
    last_sweep = conn.execute(
        "SELECT MAX(updated_at) FROM job WHERE type IN ('download', 'sync_artists') "
        "AND state = 'done'"
    ).fetchone()[0]
    last_sweep_epoch = _iso_to_epoch(last_sweep)

    lines: list[str] = [
        "# HELP vibarr_up Whether the service is answering this scrape.",
        "# TYPE vibarr_up gauge",
        _line("vibarr_up", 1),
        "# HELP vibarr_artists_total Artists known to Vibarr.",
        "# TYPE vibarr_artists_total gauge",
        _line("vibarr_artists_total", int(artists)),
        "# HELP vibarr_videos_total Videos by workflow status.",
        "# TYPE vibarr_videos_total gauge",
    ]
    lines.extend(
        _line("vibarr_videos_total", video_totals.get(status, 0), {"status": status})
        for status in VIDEO_STATUSES
    )
    lines.extend(
        [
            "# HELP vibarr_candidates_total Discovery candidates by decision status.",
            "# TYPE vibarr_candidates_total gauge",
        ]
    )
    lines.extend(
        _line("vibarr_candidates_total", candidate_totals.get(status, 0), {"status": status})
        for status in CANDIDATE_STATUSES
    )
    lines.extend(
        [
            "# HELP vibarr_downloads_total Videos downloaded at least once.",
            "# TYPE vibarr_downloads_total counter",
            _line("vibarr_downloads_total", int(downloads)),
            "# HELP vibarr_download_failures_total Failed downloads by error class.",
            "# TYPE vibarr_download_failures_total counter",
        ]
    )
    lines.extend(
        _line(
            "vibarr_download_failures_total",
            error_totals.get(error_class, 0),
            {"error_class": error_class},
        )
        for error_class in ERROR_CLASSES
    )
    lines.extend(
        [
            "# HELP vibarr_queue_depth Jobs waiting, retrying or running.",
            "# TYPE vibarr_queue_depth gauge",
            _line("vibarr_queue_depth", int(queue_depth)),
            "# HELP vibarr_plex_refresh_total Plex refresh passes that completed a call.",
            "# TYPE vibarr_plex_refresh_total counter",
            _line("vibarr_plex_refresh_total", plex_ok),
            "# HELP vibarr_plex_refresh_failures_total Plex refresh calls that raised.",
            "# TYPE vibarr_plex_refresh_failures_total counter",
            _line("vibarr_plex_refresh_failures_total", plex_failed),
            "# HELP vibarr_jobs_total Jobs by state.",
            "# TYPE vibarr_jobs_total gauge",
        ]
    )
    lines.extend(
        _line("vibarr_jobs_total", job_totals.get(state, 0), {"state": state})
        for state in JOB_STATES
    )
    lines.extend(
        [
            "# HELP vibarr_last_successful_sweep_timestamp_seconds "
            "Unix time of the last completed sweep job.",
            "# TYPE vibarr_last_successful_sweep_timestamp_seconds gauge",
            _line(
                "vibarr_last_successful_sweep_timestamp_seconds",
                0 if last_sweep_epoch is None else round(last_sweep_epoch),
            ),
        ]
    )
    return "\n".join(lines) + "\n"


@router.get("/metrics", dependencies=[Depends(require_api_key)])
def metrics(request: Request) -> PlainTextResponse:
    """Prometheus text exposition built from the live database."""
    return PlainTextResponse(
        render(get_db(request)), media_type="text/plain; version=0.0.4; charset=utf-8"
    )
