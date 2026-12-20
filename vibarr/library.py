"""Shared library vocabulary: which video rows are *known* and which are *obtained*.

This is the single place the UI and the API both call, so they can never disagree about
what a library row is:

- **known**: ``decision <> 'rejected'`` (a NULL decision — every pending row — counts) or
  the status is ``downloaded``/``unlinked`` (an obtained row always stays visible, even if
  its decision says ``rejected``).
- **obtained**: the status is ``downloaded``/``unlinked`` **and** ``path`` is a non-empty
  string.  ``unlinked`` is obtained: the file is on disk in the global layout, it just has
  no track link.

The SQL fragments and the Python row helpers below implement identical rules.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal, cast

LibraryState = Literal["obtained", "pending", "failed", "ignored"]

OBTAINED_STATUSES: Final[tuple[str, ...]] = ("downloaded", "unlinked")

KNOWN_SQL: Final[str] = (
    "(COALESCE(v.decision, '') <> 'rejected' OR v.status IN ('downloaded', 'unlinked'))"
)
OBTAINED_SQL: Final[str] = (
    "(v.status IN ('downloaded', 'unlinked') AND v.path IS NOT NULL AND v.path <> '')"
)
_KNOWN_OBTAINED: Final[str] = f"({KNOWN_SQL} AND {OBTAINED_SQL})"
_KNOWN_NOT_OBTAINED: Final[str] = f"({KNOWN_SQL} AND NOT {OBTAINED_SQL})"

VIDEO_COLUMNS: Final[str] = (
    "v.video_id, v.title, v.song_title, v.album, v.year, v.duration_s, v.content_type, "
    "v.content_class, v.status, v.decision, v.thumb_url, v.score, v.published_at, v.quality, "
    "v.size_bytes, v.path"
)


@dataclass(frozen=True, slots=True)
class LibraryCounts:
    """Per-artist (or library-wide) counts of the known/obtained vocabulary."""

    known: int = 0
    obtained: int = 0
    not_obtained: int = 0
    failed: int = 0
    ignored: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "known": self.known,
            "obtained": self.obtained,
            "not_obtained": self.not_obtained,
            "failed": self.failed,
            "ignored": self.ignored,
        }


def is_known(row: Mapping[str, object]) -> bool:
    """True when a video row belongs in the library (rejected candidates are hidden)."""
    decision = row.get("decision")
    status = row.get("status")
    return decision != "rejected" or status in OBTAINED_STATUSES


def is_obtained(row: Mapping[str, object]) -> bool:
    """True when the row's file has been placed (``downloaded``/``unlinked`` with a path)."""
    status = row.get("status")
    path = row.get("path")
    return status in OBTAINED_STATUSES and isinstance(path, str) and path != ""


def library_state(status: str) -> LibraryState:
    """Map a video status onto the four library states the UI/API expose."""
    if status in OBTAINED_STATUSES:
        return "obtained"
    if status == "failed":
        return "failed"
    if status == "ignored":
        return "ignored"
    return "pending"


def all_library_counts(conn: sqlite3.Connection) -> dict[int, LibraryCounts]:
    """One grouped query: every artist that has video rows mapped to its counts."""
    rows = conn.execute(
        "SELECT v.artist_id, "
        f"SUM(CASE WHEN {KNOWN_SQL} THEN 1 ELSE 0 END), "
        f"SUM(CASE WHEN {_KNOWN_OBTAINED} THEN 1 ELSE 0 END), "
        f"SUM(CASE WHEN {_KNOWN_NOT_OBTAINED} THEN 1 ELSE 0 END), "
        f"SUM(CASE WHEN {KNOWN_SQL} AND v.status = 'failed' THEN 1 ELSE 0 END), "
        f"SUM(CASE WHEN {KNOWN_SQL} AND v.status = 'ignored' THEN 1 ELSE 0 END) "
        "FROM video v GROUP BY v.artist_id"
    ).fetchall()
    counts: dict[int, LibraryCounts] = {}
    for row in rows:
        counts[int(row[0])] = LibraryCounts(
            known=int(row[1] or 0),
            obtained=int(row[2] or 0),
            not_obtained=int(row[3] or 0),
            failed=int(row[4] or 0),
            ignored=int(row[5] or 0),
        )
    return counts


def artist_library_counts(conn: sqlite3.Connection, artist_id: int) -> LibraryCounts:
    """One artist's counts (all zeros when it has no video rows)."""
    return all_library_counts(conn).get(artist_id, LibraryCounts())


def artist_entry(conn: sqlite3.Connection, artist_id: int) -> dict[str, object] | None:
    """One artist as the library sees it, or ``None`` for an unknown id."""
    row = conn.execute(
        "SELECT id, name, mbid, enabled FROM artist WHERE id = ?", (artist_id,)
    ).fetchone()
    if row is None:
        return None
    return {
        "id": int(row["id"]),
        "name": str(row["name"]),
        "mbid": str(row["mbid"]) if row["mbid"] is not None else None,
        "enabled": bool(row["enabled"]),
    }


def library_artists(conn: sqlite3.Connection, q: str | None = None) -> list[dict[str, object]]:
    """Every artist (including zero-known ones) with its counts, ordered by name.

    ``q`` is a case-insensitive substring filter on the artist name; blank/absent means no
    filter.
    """
    needle = q.strip().casefold() if q else ""
    counts = all_library_counts(conn)
    rows = conn.execute(
        "SELECT id, name, mbid, enabled FROM artist ORDER BY name COLLATE NOCASE, id"
    ).fetchall()
    artists: list[dict[str, object]] = []
    for row in rows:
        name = str(row["name"])
        if needle and needle not in name.casefold():
            continue
        artist_id = int(row["id"])
        artists.append(
            {
                "id": artist_id,
                "name": name,
                "mbid": str(row["mbid"]) if row["mbid"] is not None else None,
                "enabled": bool(row["enabled"]),
                "counts": counts.get(artist_id, LibraryCounts()).as_dict(),
            }
        )
    return artists


def library_videos(conn: sqlite3.Connection, artist_id: int) -> list[sqlite3.Row]:
    """One artist's known videos, ordered year (undated last), album, song/title, id."""
    rows = conn.execute(
        f"SELECT {VIDEO_COLUMNS} FROM video v "
        f"WHERE v.artist_id = ? AND {KNOWN_SQL} "
        "ORDER BY v.year IS NULL, v.year, COALESCE(v.album, '') COLLATE NOCASE, "
        "COALESCE(v.song_title, v.title) COLLATE NOCASE, v.video_id",
        (artist_id,),
    ).fetchall()
    return [cast(sqlite3.Row, row) for row in rows]


def class_counts(conn: sqlite3.Connection) -> dict[int, dict[str, int]]:
    """Per-artist counts of known videos by content class (NULL counted as unclassified)."""
    rows = conn.execute(
        "SELECT v.artist_id, COALESCE(v.content_class, 'unclassified') AS cls, "
        f"COUNT(*) AS n FROM video v WHERE {KNOWN_SQL} "
        "GROUP BY v.artist_id, COALESCE(v.content_class, 'unclassified') "
        "ORDER BY v.artist_id, cls"
    ).fetchall()
    counts: dict[int, dict[str, int]] = {}
    for row in rows:
        counts.setdefault(int(row["artist_id"]), {})[str(row["cls"])] = int(row["n"])
    return counts


def library_video_payload(row: sqlite3.Row) -> dict[str, object]:
    """The exact 18-key JSON shape of one library video."""
    return {
        "video_id": str(row["video_id"]),
        "title": str(row["title"]),
        "song_title": str(row["song_title"]) if row["song_title"] is not None else None,
        "album": str(row["album"]) if row["album"] is not None else None,
        "year": int(row["year"]) if row["year"] is not None else None,
        "duration_s": int(row["duration_s"]) if row["duration_s"] is not None else None,
        "content_type": str(row["content_type"]),
        "content_class": str(row["content_class"]) if row["content_class"] is not None else None,
        "status": str(row["status"]),
        "decision": str(row["decision"]) if row["decision"] is not None else None,
        "thumb_url": str(row["thumb_url"]) if row["thumb_url"] is not None else None,
        "score": int(row["score"]) if row["score"] is not None else None,
        "published_at": str(row["published_at"]) if row["published_at"] is not None else None,
        "quality": str(row["quality"]) if row["quality"] is not None else None,
        "size_bytes": int(row["size_bytes"]) if row["size_bytes"] is not None else None,
        "path": str(row["path"]) if row["path"] is not None else None,
        "obtained": is_obtained({"status": row["status"], "path": row["path"]}),
        "library_state": library_state(str(row["status"])),
    }
