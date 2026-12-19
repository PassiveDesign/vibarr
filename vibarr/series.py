"""Data helpers for the ``plex-series`` share layout: episode numbers and show metadata.

The series layout presents each artist as a show and each music video as an episode of
``Season 01`` (findings §V6-0, §V6-2.1).  Two pieces of state live in the database: the
persisted episode number on the ``video`` row (``video.episode_number``, migration ``0003``)
and the artist row the ``tvshow.nfo`` is built from.  This module owns both:

* :func:`pending_episode_number` — read-only preview of the number a placement would get;
* :func:`ensure_episode_number` — persists the next free number per artist exactly once
  (an assigned number is never changed), inside its own ``BEGIN IMMEDIATE`` transaction;
* :func:`show_meta` — the :class:`vibarr.nfo.ShowMeta` for an artist's ``tvshow.nfo``;
* :func:`placed_metadata` — the one metadata assembler (:func:`download.assemble_metadata`)
  for an already-placed file, reusing the sibling ``.info.json`` release date.

The module imports :mod:`vibarr.download` lazily inside :func:`placed_metadata` only:
``download`` imports this module at module level, so a top-level import would be a cycle.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

from vibarr import nfo

if TYPE_CHECKING:
    from vibarr.download import VideoRecord


def _next_number(conn: sqlite3.Connection, artist_id: int) -> int:
    """``MAX(episode_number) + 1`` for ``artist_id`` (1 when the artist has no number yet)."""
    row = conn.execute(
        "SELECT COALESCE(MAX(episode_number), 0) + 1 FROM video "
        "WHERE artist_id = ? AND episode_number IS NOT NULL",
        (artist_id,),
    ).fetchone()
    return int(row[0]) if row is not None else 1


def pending_episode_number(conn: sqlite3.Connection, video: VideoRecord) -> int:
    """The persisted episode number, or the next free number for the artist — writes nothing."""
    if video.episode_number is not None:
        return video.episode_number
    return _next_number(conn, video.artist_id)


def ensure_episode_number(conn: sqlite3.Connection, video: VideoRecord) -> int:
    """Return the video's episode number, persisting ``MAX + 1`` for its artist when unset.

    An existing number is returned unchanged and nothing is written.  The allocation runs in
    one ``BEGIN IMMEDIATE`` transaction so concurrent placements of one artist serialize on
    the database writer; the partial unique index ``idx_video_episode`` is the backstop.  On
    any exception the transaction is rolled back and the exception re-raised.
    """
    if video.episode_number is not None:
        return video.episode_number
    conn.execute("BEGIN IMMEDIATE")
    try:
        number = _next_number(conn, video.artist_id)
        conn.execute(
            "UPDATE video SET episode_number = ? WHERE video_id = ? AND episode_number IS NULL",
            (number, video.video_id),
        )
        conn.commit()
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return number


def show_meta(conn: sqlite3.Connection, artist_id: int) -> nfo.ShowMeta:
    """Build the ``tvshow.nfo`` metadata for one artist; raises :class:`LookupError` when absent.

    ``premiered`` is the earliest publish date (``YYYY-MM-DD``) of the artist's placed videos
    and ``genres`` is ``Music Video`` plus the content-type genres of those videos in
    :data:`vibarr.nfo.CONTENT_GENRES` order.  ``overview`` is passed raw (the NFO builder
    cleans it).
    """
    row = conn.execute(
        "SELECT id, name, mbid, overview FROM artist WHERE id = ?",
        (artist_id,),
    ).fetchone()
    if row is None:
        raise LookupError(f"artist {artist_id} not found")
    premiered_row = conn.execute(
        "SELECT MIN(substr(published_at, 1, 10)) FROM video WHERE artist_id = ? "
        "AND status IN ('downloaded', 'unlinked') "
        "AND published_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'",
        (artist_id,),
    ).fetchone()
    premiered = (
        str(premiered_row[0])
        if premiered_row is not None and premiered_row[0] is not None
        else None
    )
    present = {
        str(content_row[0])
        for content_row in conn.execute(
            "SELECT DISTINCT content_type FROM video WHERE artist_id = ? "
            "AND status IN ('downloaded', 'unlinked')",
            (artist_id,),
        ).fetchall()
    }
    genres = tuple(
        dict.fromkeys(
            [
                nfo.CONTENT_GENRES["music_video"],
                *(nfo.CONTENT_GENRES[t] for t in nfo.CONTENT_GENRES if t in present),
            ]
        )
    )
    return nfo.ShowMeta(
        artist_id=int(row["id"]),
        artist_name=str(row["name"]),
        artist_mbid=str(row["mbid"]) if row["mbid"] is not None else None,
        overview=str(row["overview"]) if row["overview"] is not None else None,
        premiered=premiered,
        genres=genres,
    )


def placed_metadata(video: VideoRecord, path: Path) -> nfo.Metadata:
    """The episode metadata for an already-placed file, via :func:`download.assemble_metadata`.

    The release date prefers the sibling ``<stem>.info.json`` yt-dlp wrote and falls back to
    the row's ``published_at`` (``YYYY-MM-DD``).  No IMVDb lookup is made, so ``director`` is
    ``None`` — the same rule as ``nfo-refresh``.
    """
    from vibarr import download  # function-local import: download imports series at module level

    info = nfo._sibling_info_json(path)
    release_date = download.release_date(info) or nfo._iso_date(video.published_at)
    return download.assemble_metadata(
        video,
        release_date=release_date,
        director=None,
        downloaded_at=video.downloaded_at,
        quality=video.quality,
    )
