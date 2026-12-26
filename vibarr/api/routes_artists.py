"""Artist API: listing with per-artist counts, channel override/approval, sync, stats.

All routes sit behind the ``X-Api-Key`` guard (plan §0.4).  Counts that belong to later
milestones (downloads, unlinks, failures) are computed from the ``video`` table, so they are
honest zeros at M1 and stay correct as M2/M3 populate it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from typing import cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict

from vibarr import channels, download, worker
from vibarr.api.deps import get_db, get_settings, require_api_key
from vibarr.channels import UC_RE, parse_youtube_target
from vibarr.config import Settings
from vibarr.models import ChannelRole
from vibarr.scheduler import refresh_configured

router = APIRouter(prefix="/api", dependencies=[Depends(require_api_key)])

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


class ChannelRequest(BaseModel):
    """Operator-supplied channel: a canonical id or any YouTube URL to resolve."""

    model_config = ConfigDict(extra="forbid")

    channel_id: str | None = None
    url: str | None = None
    role: ChannelRole = "official"
    verified: bool = True


def _count_map(conn: sqlite3.Connection, sql: str) -> dict[str, int]:
    return {str(row[0]): int(row[1]) for row in conn.execute(sql).fetchall()}


def _group_counts(conn: sqlite3.Connection, sql: str) -> dict[int, dict[str, int]]:
    grouped: dict[int, dict[str, int]] = {}
    for row in conn.execute(sql).fetchall():
        grouped.setdefault(int(row[0]), {})[str(row[1])] = int(row[2])
    return grouped


def channel_payload(row: sqlite3.Row | Mapping[str, object]) -> dict[str, object]:
    """JSON shape shared by the API and the UI."""
    return {
        "id": int(cast(int, row["id"])),
        "channel_id": str(row["channel_id"]),
        "url": str(row["url"]) if row["url"] is not None else None,
        "role": str(row["role"]),
        "verified": bool(row["verified"]),
        "source": str(row["source"]),
        "approved_by": str(row["approved_by"]) if row["approved_by"] is not None else None,
        "added_at": str(row["added_at"]),
    }


def artist_summaries(conn: sqlite3.Connection) -> list[dict[str, object]]:
    """Every artist with its channel list and found/downloaded/unlinked/failed counts."""
    video_counts = _group_counts(
        conn, "SELECT artist_id, status, COUNT(*) FROM video GROUP BY artist_id, status"
    )
    channel_rows: dict[int, list[dict[str, object]]] = {}
    for row in conn.execute(
        "SELECT id, artist_id, channel_id, url, role, verified, source, approved_by, added_at "
        "FROM artist_channel ORDER BY artist_id, id"
    ).fetchall():
        channel_rows.setdefault(int(row["artist_id"]), []).append(channel_payload(row))

    summaries: list[dict[str, object]] = []
    for row in conn.execute("SELECT * FROM artist ORDER BY name").fetchall():
        artist_id = int(row["id"])
        per_status = video_counts.get(artist_id, {})
        artist_channels = channel_rows.get(artist_id, [])
        summaries.append(
            {
                "id": artist_id,
                "name": str(row["name"]),
                "mbid": str(row["mbid"]) if row["mbid"] is not None else None,
                "enabled": bool(row["enabled"]),
                "monitored": bool(row["monitored"]),
                "has_track_files": bool(row["has_track_files"]),
                "last_synced_at": (
                    str(row["last_synced_at"]) if row["last_synced_at"] is not None else None
                ),
                "counts": {
                    "found": sum(per_status.values()),
                    "downloaded": per_status.get("downloaded", 0),
                    "unlinked": per_status.get("unlinked", 0),
                    "failed": per_status.get("failed", 0),
                },
                "channels": artist_channels,
                "channel_counts": {
                    "total": len(artist_channels),
                    "verified": sum(
                        1
                        for channel in artist_channels
                        if channel["verified"] and channel["role"] != "inferred"
                    ),
                    "inferred": sum(
                        1 for channel in artist_channels if channel["role"] == "inferred"
                    ),
                },
            }
        )
    return summaries


def find_artists(
    conn: sqlite3.Connection,
    *,
    q: str | None = None,
    enabled: bool | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> tuple[int, list[dict[str, object]]]:
    """Artists by name part and state, plus the total before paging."""
    needle = q.strip().casefold() if q else ""
    found = [
        artist
        for artist in artist_summaries(conn)
        if needle in str(artist["name"]).casefold()
        and (enabled is None or artist["enabled"] is enabled)
    ]
    end = None if limit is None else offset + limit
    return len(found), found[offset:end]


def artist_tracks(
    conn: sqlite3.Connection,
    artist_id: int,
    *,
    q: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, object]:
    """One artist's tracks with the ``track_ref_id`` that relink needs."""
    _artist_row(conn, artist_id)
    needle = q.strip().casefold() if q else ""
    found = [
        row
        for row in conn.execute(
            "SELECT id, title, album_title, album_year, duration_ms, has_file FROM track_ref "
            "WHERE artist_id = ? ORDER BY album_title, absolute_track_number, title, id",
            (artist_id,),
        ).fetchall()
        if needle in str(row["title"]).casefold()
    ]
    tracks = [
        {
            "track_ref_id": int(row["id"]),
            "title": str(row["title"]),
            "album": str(row["album_title"]) if row["album_title"] is not None else None,
            "year": int(row["album_year"]) if row["album_year"] is not None else None,
            "duration_s": (
                int(row["duration_ms"]) / 1000 if row["duration_ms"] is not None else None
            ),
            "has_file": bool(row["has_file"]),
        }
        for row in found[offset : offset + limit]
    ]
    return {"artist_id": artist_id, "total": len(found), "tracks": tracks}


def _artist_row(conn: sqlite3.Connection, artist_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT id, name FROM artist WHERE id = ?", (artist_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="artist not found")
    return cast(sqlite3.Row, row)


def _resolve_channel(settings: Settings, raw: str) -> str:
    raw = raw.strip()
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="channel_id or url is required",
        )
    if UC_RE.match(raw):
        return raw
    target = parse_youtube_target(raw)
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="not a YouTube channel URL"
        )
    if target.channel_id is not None:
        return target.channel_id
    if target.probe_url is not None:
        resolved = channels.build_probe(settings).resolve(target.probe_url).channel_id
        if resolved is not None:
            return resolved
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail="could not resolve a canonical channel id",
    )


@router.get("/artists")
def list_artists(
    request: Request,
    q: str | None = None,
    enabled: bool | None = None,
    limit: int | None = Query(default=None, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> list[dict[str, object]]:
    """Every connected artist, with counts and channels; optionally filtered and paged."""
    _, artists = find_artists(get_db(request), q=q, enabled=enabled, limit=limit, offset=offset)
    return artists


@router.get("/artists/{artist_id}/tracks")
def list_artist_tracks(
    request: Request,
    artist_id: int,
    q: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    """One artist's tracks: the source of relink's ``track_ref_id``."""
    return artist_tracks(get_db(request), artist_id, q=q, limit=limit, offset=offset)


@router.get("/artists/{artist_id}/channels")
def list_artist_channels(request: Request, artist_id: int) -> dict[str, object]:
    """Every channel row for one artist."""
    conn = get_db(request)
    _artist_row(conn, artist_id)
    return {
        "artist_id": artist_id,
        "channels": [channel_payload(row) for row in _channel_rows(conn, artist_id)],
    }


def set_channel(
    settings: Settings,
    conn: sqlite3.Connection,
    artist_id: int,
    *,
    raw: str,
    role: ChannelRole,
    verified: bool,
) -> dict[str, object]:
    """Add, override or verify a channel given as an id or a URL."""
    _artist_row(conn, artist_id)
    channel_id = _resolve_channel(settings, raw)
    channels.add_channel(
        conn,
        artist_id=artist_id,
        channel_id=channel_id,
        role=role,
        source="override",
        verified=verified,
        approved_by="user",
        url=channels.canonical_channel_url(channel_id),
    )
    row = conn.execute(
        "SELECT id, artist_id, channel_id, url, role, verified, source, approved_by, added_at "
        "FROM artist_channel WHERE artist_id = ? AND channel_id = ?",
        (artist_id, channel_id),
    ).fetchone()
    return {"artist_id": artist_id, "channel": channel_payload(row) if row is not None else None}


@router.post("/artists/{artist_id}/channels", status_code=status.HTTP_201_CREATED)
def add_artist_channel(request: Request, artist_id: int, body: ChannelRequest) -> dict[str, object]:
    """Add, override or verify a channel.  Operator input always wins over seeds."""
    return set_channel(
        get_settings(request),
        get_db(request),
        artist_id,
        raw=body.channel_id or body.url or "",
        role=body.role,
        verified=body.verified,
    )


def start_sync(
    settings: Settings, conn: sqlite3.Connection, artist_id: int | None
) -> dict[str, object]:
    """Queue a sync of one artist's tracks, or of everything when ``artist_id`` is ``None``."""
    if artist_id is not None:
        _artist_row(conn, artist_id)
        job_id = worker.enqueue(conn, "sync_tracks", {"artist_id": artist_id})
        return {"artist_id": artist_id, "job_id": job_id, "status": "queued"}
    if not refresh_configured(settings):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="no artist source is configured",
        )
    queued = worker.enqueue_if_absent(conn, "sync_artists")
    return {
        "artist_id": None,
        "job_id": queued,
        "status": "queued" if queued is not None else "already_queued",
    }


@router.post("/artists/{artist_id}/sync", status_code=status.HTTP_202_ACCEPTED)
def sync_artist(request: Request, artist_id: int) -> dict[str, object]:
    """Queue a track refresh for one artist."""
    return start_sync(get_settings(request), get_db(request), artist_id)


@router.post("/sync", status_code=status.HTTP_202_ACCEPTED)
def sync_everything(request: Request) -> dict[str, object]:
    """Queue a full sync of the artists and their tracks."""
    return start_sync(get_settings(request), get_db(request), None)


@router.post("/artists/{artist_id}/dry-run")
def artist_dry_run(request: Request, artist_id: int) -> dict[str, object]:
    """Preview every pending video's target path and filename — for every mode.

    The safety surface from plan §M4.3: nothing is written, and the paths come from the
    same :func:`vibarr.download.resolve_target` the writer calls, so a preview cannot
    disagree with what the sweep would do.
    """
    conn = get_db(request)
    _artist_row(conn, artist_id)
    settings = get_settings(request)
    entries = download.dry_run(settings, conn, artist_ids=[artist_id])
    return {
        "artist_id": artist_id,
        "configured_mode": str(settings.output_mode),
        "modes": list(download.PLACEMENT_MODES),
        "videos": [entry.as_dict() for entry in entries],
    }


@router.get("/stats")
def stats(request: Request) -> dict[str, object]:
    """Exact shape from plan §M1.4 — pure COUNTs, no operator data."""
    conn = get_db(request)
    artists = conn.execute(
        "SELECT COUNT(*) AS total, COALESCE(SUM(enabled), 0) AS enabled FROM artist"
    ).fetchone()
    video_totals = _count_map(conn, "SELECT status, COUNT(*) FROM video GROUP BY status")
    candidate_totals = _count_map(conn, "SELECT status, COUNT(*) FROM candidate GROUP BY status")
    job_totals = _count_map(conn, "SELECT state, COUNT(*) FROM job GROUP BY state")
    videos_total = conn.execute("SELECT COUNT(*) FROM video").fetchone()[0]
    candidates_total = conn.execute("SELECT COUNT(*) FROM candidate").fetchone()[0]
    jobs_total = conn.execute("SELECT COUNT(*) FROM job").fetchone()[0]
    return {
        "artists": {"total": int(artists["total"]), "enabled": int(artists["enabled"])},
        "videos": {
            "total": int(videos_total),
            "by_status": {name: video_totals.get(name, 0) for name in VIDEO_STATUSES},
        },
        "candidates": {
            "total": int(candidates_total),
            "by_status": {name: candidate_totals.get(name, 0) for name in CANDIDATE_STATUSES},
        },
        "jobs": {
            "total": int(jobs_total),
            "by_state": {name: job_totals.get(name, 0) for name in JOB_STATES},
        },
    }


def _channel_rows(conn: sqlite3.Connection, artist_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, artist_id, channel_id, url, role, verified, source, approved_by, added_at "
        "FROM artist_channel WHERE artist_id = ? ORDER BY id",
        (artist_id,),
    ).fetchall()
