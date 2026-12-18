"""Plex API: refresh-on-demand and the refresh status the UI banner reads.

Two routes, both behind the ``X-Api-Key`` guard:

* ``POST /api/plex/refresh`` queues one ``plex_refresh`` job.  The handler scans and
  refreshes every artist with a placed file, skipping anything inside its debounce window,
  so calling this repeatedly is cheap (plan §M4.1).  Returns ``{"queued": bool, "job_id"}``
  — ``queued`` is false when an identical job is already waiting.
* ``GET /api/plex/status`` reports whether refresh is configured, the resolved section, the
  debounce windows and the most recent failures (the same rows ``/ui/settings`` renders).

Both are read-only with respect to the library: a scan and a metadata refresh never touch a
file, and Vibarr has no Plex write path beyond those two documented calls.
"""

from __future__ import annotations

import logging
import sqlite3

from fastapi import APIRouter, Depends, Request

from vibarr import plex_refresh, worker
from vibarr.api.deps import get_db, get_settings, require_api_key
from vibarr.config import Settings

logger = logging.getLogger("vibarr.api.plex")

router = APIRouter(prefix="/api/plex", dependencies=[Depends(require_api_key)])


def enqueue_refresh(conn: sqlite3.Connection, settings: Settings) -> dict[str, object]:
    """Queue one debounced refresh pass; coalesces with an already-waiting job."""
    if not plex_refresh.enabled(settings):
        return {"queued": False, "reason": "plex_refresh_disabled", "job_id": None}
    existing = conn.execute(
        "SELECT id FROM job WHERE type = 'plex_refresh' AND state IN ('queued', 'running') "
        "ORDER BY id LIMIT 1"
    ).fetchone()
    if existing is not None:
        return {"queued": False, "reason": "already_pending", "job_id": int(existing["id"])}
    job_id = worker.enqueue(conn, "plex_refresh", {"source": "api"})
    return {"queued": True, "job_id": job_id}


@router.post("/refresh")
def refresh(request: Request) -> dict[str, object]:
    """Queue a Plex refresh pass (scan + per-artist metadata refresh)."""
    result = enqueue_refresh(get_db(request), get_settings(request))
    logger.info("plex refresh requested", extra={"event": "plex_refresh_requested", **result})
    return result


@router.get("/status")
def status(request: Request) -> dict[str, object]:
    """Refresh configuration, debounce windows and the latest failures."""
    settings = get_settings(request)
    conn = get_db(request)
    failures = plex_refresh.recent_failures(conn)
    return {
        "enabled": plex_refresh.enabled(settings),
        "section_id": settings.plex_section_id or None,
        "video_section_id": settings.plex_video_section_id or None,
        "video_section_enabled": plex_refresh.video_section_enabled(settings),
        "artist_debounce_s": settings.plex_refresh_artist_debounce_s,
        "library_debounce_s": settings.plex_refresh_library_debounce_s,
        "placements": len(plex_refresh.placed_artist_ids(conn)),
        "recent_failures": [dict(failure) for failure in failures],
    }
