"""The track-match rule (VIBARR-17): keep only videos that match a track Lidarr lists.

"Match" is the title and duration gate of :mod:`vibarr.matching`; the confidence floor only
decides whether the video is also linked.  A rule rejection carries ``error_class =
'no_track_match'`` and ``decided_by = 'auto'``, so it is never mistaken for a human decision and
is undone when a later sync brings a matching track.  Files are deleted in exactly one place,
:func:`apply_after_sync`, and only through :func:`vibarr.storage.remove_owned_file`.

``discovery`` and ``download`` import this module, so it imports them inside functions.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from typing import Final, Literal

from vibarr import matching
from vibarr.config import Settings

logger = logging.getLogger("vibarr.track_rule")

REASON: Final[str] = "no_track_match"
MESSAGE: Final[str] = "no track Lidarr lists for this artist matches the title and duration"

Verdict = Literal["match", "unknown", "none"]


def relinked(conn: sqlite3.Connection, video_id: str) -> bool:
    """True when a human linked this video to a track (now or under an older version)."""
    row = conn.execute(
        "SELECT 1 FROM event WHERE video_id = ? AND kind = 'video_relinked' "
        "UNION ALL SELECT 1 FROM video WHERE video_id = ? AND version_note = 'relinked by user' "
        "LIMIT 1",
        (video_id, video_id),
    ).fetchone()
    return row is not None


def human_decided(conn: sqlite3.Connection, video_id: str) -> bool:
    """True when a human approved, rejected or relinked this video under any artist."""
    if relinked(conn, video_id):
        return True
    row = conn.execute(
        "SELECT 1 FROM candidate WHERE video_id = ? AND decided_by = 'user' "
        "UNION ALL SELECT 1 FROM video WHERE video_id = ? AND decision = 'approved' "
        "UNION ALL SELECT 1 FROM event WHERE video_id = ? AND kind = 'video_approved' LIMIT 1",
        (video_id, video_id, video_id),
    ).fetchone()
    return row is not None


@dataclass(frozen=True, slots=True)
class Evaluation:
    """The verdict, the artist whose track matched, and the Lidarr artists consulted."""

    verdict: Verdict
    artist_id: int | None
    lidarr_artists: frozenset[int]


class Evaluator:
    """Matches stored videos against stored tracks; caches each artist's tracks."""

    def __init__(self, settings: Settings, conn: sqlite3.Connection) -> None:
        self._settings = settings
        self._conn = conn
        self._tracks: dict[int, tuple[matching.TrackCandidate, ...]] = {}

    def _tracks_of(self, artist_id: int) -> tuple[matching.TrackCandidate, ...]:
        from vibarr import discovery

        if artist_id not in self._tracks:
            self._tracks[artist_id] = discovery._track_candidates(self._conn, artist_id)
        return self._tracks[artist_id]

    def evaluate(self, video_id: str) -> Evaluation:
        """Check the video under its owner and under every artist it is a candidate for."""
        rows = self._conn.execute(
            "SELECT 0 AS rank, c.artist_id, a.name, a.lidarr_artist_id, c.title, c.duration_s, "
            "c.album, c.year FROM candidate c JOIN artist a ON a.id = c.artist_id "
            "WHERE c.video_id = ? "
            "UNION ALL SELECT 1, v.artist_id, a.name, a.lidarr_artist_id, v.title, v.duration_s, "
            "v.album, v.year FROM video v JOIN artist a ON a.id = v.artist_id "
            "WHERE v.video_id = ? ORDER BY 1, 2",
            (video_id, video_id),
        ).fetchall()
        lidarr_artists = frozenset(
            int(row["artist_id"]) for row in rows if row["lidarr_artist_id"] is not None
        )
        verdict: Verdict = "none"
        for row in rows:
            artist_id = int(row["artist_id"])
            tracks = self._tracks_of(artist_id)
            duration = int(row["duration_s"]) if row["duration_s"] is not None else None
            match = matching.match_track(
                video_title=str(row["title"]),
                video_duration_s=duration,
                candidates=tracks,
                artist_name=str(row["name"]),
                album_title=str(row["album"]) if row["album"] is not None else None,
                year=int(row["year"]) if row["year"] is not None else None,
                tolerance_s=self._settings.duration_tolerance_s,
            )
            if match.passed_gates:
                return Evaluation("match", artist_id, lidarr_artists)
            undecidable = tracks if not duration else [t for t in tracks if not t.duration_s]
            if matching.best_title_match(
                video_title=str(row["title"]),
                candidates=undecidable,
                artist_name=str(row["name"]),
            ):
                verdict = "unknown"
        return Evaluation(verdict, None, lidarr_artists)
