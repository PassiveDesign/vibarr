"""Upgrade command: rename obtained music-videos-share files off the Plex type token.

``rename-share`` renames every obtained file recorded in ``video.path`` that lives under
``VIBARR_MUSICVIDEOS_DIR`` and still ends in a Plex music-video type token (v0.5.0 wrote
``<Artist> - <Song>-video.mp4``) to its tokenless share name, renames the sidecars that
share the old stem, and updates ``video.path``.  It never reads or writes media content,
never overwrites (a target collision is a reported ``conflict`` that leaves the video,
its sidecars and the row untouched), never renames sidecars of a missing video, refuses
paths outside the share (``outside``), and is idempotent: a second run reports
``renamed: 0``.  It is a maintenance command like ``nfo-refresh``: no job row, no network.

The six JSON keys are ``checked``, ``renamed``, ``unchanged``, ``missing``, ``outside``
and ``conflicts``; ``checked`` covers every row inside the share (renamed, unchanged,
missing or conflicting) and ``outside`` is counted separately.  Symlink-mode inline links
in album folders are not recorded in the database and are not repointed here: paths
outside ``VIBARR_MUSICVIDEOS_DIR`` are never touched.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from vibarr import download, naming, storage
from vibarr.config import Settings

logger = logging.getLogger("vibarr.rename")

#: Sidecars derived from the video stem (the stems nfo.py writes/reads plus yt-dlp's two).
SIDECAR_SUFFIXES: Final[tuple[str, ...]] = (
    ".nfo",
    ".jpg",
    "-fanart.jpg",
    "-thumb.jpg",
    ".description",
    ".info.json",
)


@dataclass(frozen=True, slots=True)
class RenameReport:
    """Counts for one ``rename-share`` pass; ``as_dict()`` is the one JSON summary line."""

    checked: int = 0
    renamed: int = 0
    unchanged: int = 0
    missing: int = 0
    outside: int = 0
    conflicts: int = 0

    def as_dict(self) -> dict[str, int]:
        """JSON-ready summary printed by the CLI (keys in the documented order)."""
        return {
            "checked": self.checked,
            "renamed": self.renamed,
            "unchanged": self.unchanged,
            "missing": self.missing,
            "outside": self.outside,
            "conflicts": self.conflicts,
        }


def _sidecar_pairs(path: Path, target: Path) -> tuple[tuple[Path, Path], ...]:
    """``(old, new)`` sidecar path pairs for every suffix, derived from the two stems."""
    return tuple(
        (
            path.parent / f"{path.stem}{suffix}",
            target.parent / f"{target.stem}{suffix}",
        )
        for suffix in SIDECAR_SUFFIXES
    )


def rename_share(settings: Settings, conn: sqlite3.Connection) -> RenameReport:
    """Rename obtained share files whose stem ends in a Plex type token to the plain name."""
    checked = renamed = unchanged = missing = outside = conflicts = 0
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
        token = naming.trailing_share_token(path.stem)
        if token is None:
            unchanged += 1
            continue
        canonical = naming.global_filename(video.artist_name, video.song, video.content_type)
        if path.name == canonical:
            unchanged += 1
            continue
        new_name = naming.strip_share_token(path.stem) + path.suffix
        target = path.with_name(new_name)
        pairs = _sidecar_pairs(path, target)
        if target.exists() or any(new.exists() for old, new in pairs if old.exists()):
            conflicts += 1
            logger.warning(
                "share rename target already exists; leaving video, sidecars and row alone",
                extra={
                    "event": "share_rename_conflict",
                    "video_id": video.video_id,
                    "old": str(path),
                    "new": str(target),
                },
            )
            continue
        path.rename(target)
        for old, new in pairs:
            if not old.is_file():
                continue
            try:
                old.rename(new)
            except OSError as exc:
                logger.warning(
                    "sidecar rename failed after the video was renamed",
                    extra={
                        "event": "sidecar_rename_failed",
                        "video_id": video.video_id,
                        "old": str(old),
                        "new": str(new),
                        "error_type": type(exc).__name__,
                    },
                )
        conn.execute(
            "UPDATE video SET path = ?, updated_at = ? WHERE video_id = ?",
            (str(target), download.now_iso(), video.video_id),
        )
        conn.commit()
        renamed += 1
        logger.info(
            "share file renamed to the tokenless name",
            extra={
                "event": "share_renamed",
                "video_id": video.video_id,
                "old": str(path),
                "new": str(target),
            },
        )
    return RenameReport(
        checked=checked,
        renamed=renamed,
        unchanged=unchanged,
        missing=missing,
        outside=outside,
        conflicts=conflicts,
    )
