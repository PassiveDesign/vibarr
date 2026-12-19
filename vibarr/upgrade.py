"""Upgrade command: move an existing music-videos share into the Plex series layout.

``upgrade-share`` migrates an existing v0.6.x share tree — ``<Artist>/<Artist> - <Song>.mp4``
plus a ``<movie>`` / ``<musicvideo>`` NFO and artwork beside it — into the ``plex-series``
layout in place.  The media file moves into ``<Artist>/Season 01/`` under the episode name
``<Artist> - S01E<nn> - <Song>.mp4`` (the media bytes are never read or rewritten); the
persisted episode number is assigned through :mod:`vibarr.series` (an existing number never
changes, a missing one gets the next free number for the artist); the superseded old-stem
``.nfo``, ``.jpg``, ``-fanart.jpg`` and ``-thumb.jpg`` sidecars are removed and counted in
``sidecars_removed``; yt-dlp's ``.description`` and ``.info.json`` are renamed to the new
stem; the series sidecar set (``<episode stem>.nfo`` ``<episodedetails>``,
``<episode stem>.jpg``, ``tvshow.nfo``, show ``poster.jpg``/``fanart.jpg`` and the season
``Season 01/Season01.jpg``) is written through :func:`vibarr.nfo.write_series_sidecars`, and
``video.path`` is updated.

The seven JSON keys are ``checked``, ``moved``, ``unchanged``, ``missing``, ``outside``,
``conflicts`` and ``sidecars_removed``; ``checked == moved + unchanged + missing +
conflicts`` and ``outside`` is counted separately.  A path outside ``VIBARR_MUSICVIDEOS_DIR``
is refused (``outside``); a video whose file is missing is counted ``missing`` and its
sidecars are never touched; a collision (the target episode or any of its sidecars already
exists) is counted ``conflicts`` and nothing is overwritten — the video, its sidecars and
the row are left alone.  The command is idempotent (a second run reports ``moved: 0``),
one-way (there is no reverse command), makes no network call and creates no job row;
symlink-mode album-folder links are not repointed — relink or re-place them.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from vibarr import download, naming, nfo, series, storage
from vibarr.config import Settings

logger = logging.getLogger("vibarr.upgrade")

#: Superseded old-stem sidecars removed after the move (the series writer rewrites them at
#: the new stem): the NFOs and the artwork names of the ``kodi``/``plex`` profiles.
SIDECARS_REMOVED: Final[tuple[str, ...]] = (".nfo", ".jpg", "-fanart.jpg", "-thumb.jpg")
#: yt-dlp's same-stem sidecars, renamed to the new stem without touching their bytes.
SIDECARS_MOVED: Final[tuple[str, ...]] = (".description", ".info.json")


@dataclass(frozen=True, slots=True)
class UpgradeReport:
    """Counts for one ``upgrade-share`` pass; ``as_dict()`` is the one JSON summary line."""

    checked: int = 0
    moved: int = 0
    unchanged: int = 0
    missing: int = 0
    outside: int = 0
    conflicts: int = 0
    sidecars_removed: int = 0

    def as_dict(self) -> dict[str, int]:
        """JSON-ready summary printed by the CLI (keys in the documented order)."""
        return {
            "checked": self.checked,
            "moved": self.moved,
            "unchanged": self.unchanged,
            "missing": self.missing,
            "outside": self.outside,
            "conflicts": self.conflicts,
            "sidecars_removed": self.sidecars_removed,
        }


def _artwork_source(path: Path) -> Path | None:
    """The old-stem art seeding the series art: ``<stem>.jpg``, ``-thumb.jpg``, ``-fanart.jpg``."""
    stem = path.with_suffix("")
    for suffix in (nfo.PLEX_POSTER_SUFFIX, "-thumb.jpg", nfo.PLEX_FANART_SUFFIX):
        candidate = stem.parent / f"{stem.name}{suffix}"
        if candidate.is_file():
            return candidate
    return None


def upgrade_share(settings: Settings, conn: sqlite3.Connection) -> UpgradeReport:
    """Move obtained share files into the ``plex-series`` layout in place (C18)."""
    checked = moved = unchanged = missing = outside = conflicts = sidecars_removed = 0
    for video in download.obtained_videos(conn):
        if not video.path:
            continue
        path = Path(video.path)
        if not storage.is_within(settings.musicvideos_dir, path):
            outside += 1
            continue
        checked += 1
        if not path.is_file():
            missing += 1
            continue
        number = series.ensure_episode_number(conn, video)
        target = (
            settings.musicvideos_dir
            / naming.show_dirname(video.artist_name)
            / naming.SEASON_DIR
            / naming.episode_filename(video.artist_name, video.song, video.content_type, number)
        )
        if path == target:
            unchanged += 1
            continue
        moved_pairs = tuple(
            (path.parent / f"{path.stem}{suffix}", target.parent / f"{target.stem}{suffix}")
            for suffix in SIDECARS_MOVED
        )
        removed_paths = tuple(path.parent / f"{path.stem}{suffix}" for suffix in SIDECARS_REMOVED)
        new_sidecars = tuple(
            (path.parent / f"{path.stem}{suffix}", target.parent / f"{target.stem}{suffix}")
            for suffix in SIDECARS_MOVED + SIDECARS_REMOVED
        )
        if target.exists() or any(new.exists() for old, new in new_sidecars if old.exists()):
            conflicts += 1
            logger.warning(
                "upgrade-share target already exists; leaving video, sidecars and row alone",
                extra={
                    "event": "upgrade_share_conflict",
                    "video_id": video.video_id,
                    "old": str(path),
                    "new": str(target),
                },
            )
            continue
        video = download.load_video(conn, video.video_id)
        meta = series.placed_metadata(video, path)
        thumbnail = _artwork_source(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        path.rename(target)
        for old, new in moved_pairs:
            if not old.is_file():
                continue
            try:
                old.rename(new)
            except OSError as exc:
                logger.warning(
                    "sidecar rename failed after the video was moved",
                    extra={
                        "event": "sidecar_rename_failed",
                        "video_id": video.video_id,
                        "old": str(old),
                        "new": str(new),
                        "error_type": type(exc).__name__,
                    },
                )
        nfo.write_series_sidecars(settings, conn, video.artist_id, target, meta, thumbnail)
        for old_sidecar in removed_paths:
            if not old_sidecar.is_file():
                continue
            old_sidecar.unlink(missing_ok=True)
            sidecars_removed += 1
        conn.execute(
            "UPDATE video SET path = ?, updated_at = ? WHERE video_id = ?",
            (str(target), download.now_iso(), video.video_id),
        )
        conn.commit()
        moved += 1
        logger.info(
            "share file moved into the plex-series layout",
            extra={
                "event": "share_upgraded",
                "video_id": video.video_id,
                "old": str(path),
                "new": str(target),
                "episode_number": number,
            },
        )
    return UpgradeReport(
        checked=checked,
        moved=moved,
        unchanged=unchanged,
        missing=missing,
        outside=outside,
        conflicts=conflicts,
        sidecars_removed=sidecars_removed,
    )
