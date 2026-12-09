"""Atomic file writes (``.part`` + ``os.replace``) and startup cleanup of partial files.

Every byte the application produces is written through :func:`atomic_write`: the payload is
written to ``<final>.part`` in the *target* directory (same filesystem as the final path),
fsynced, atomically renamed, then the directory is fsynced.  A final path is never written in
place, so a crash leaves a ``.part`` file at worst — never a truncated video.

Startup cleanup removes orphaned ``*.part`` files from the music and music-videos trees and
staging entries older than seven days.  In-flight ``.part`` files inside ``.staging`` are kept
on purpose: yt-dlp resumes them after a mid-queue restart (ASSUMPTIONS #7).  Every removal is
logged and, when a connection is supplied, recorded as an ``event`` row.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from vibarr.config import Settings

logger = logging.getLogger("vibarr.storage")

STAGING_MAX_AGE_S: Final[int] = 7 * 24 * 60 * 60


@dataclass(frozen=True, slots=True)
class Removal:
    """One file or directory removed by :func:`cleanup_partial_files`."""

    path: Path
    reason: str


def atomic_write(path: Path, data: bytes | str, *, mode: int = 0o644) -> Path:
    """Write ``data`` to ``path`` atomically; return the final path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    payload = data.encode("utf-8") if isinstance(data, str) else data

    try:
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        try:
            with os.fdopen(fd, "wb", closefd=True) as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(part, path)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        part.unlink(missing_ok=True)
    return path


def _record_removal(conn: sqlite3.Connection | None, removal: Removal) -> None:
    logger.warning(
        "removed partial file",
        extra={
            "event": "file_removed",
            "path": str(removal.path),
            "reason": removal.reason,
        },
    )
    if conn is None:
        return
    payload = json.dumps({"path": str(removal.path), "reason": removal.reason}, ensure_ascii=False)
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        "INSERT INTO event (ts, kind, payload_json) VALUES (?, 'file_removed', ?)",
        (now, payload),
    )


def _iter_part_files(root: Path) -> list[Path]:
    """Every orphaned ``*.part`` under ``root`` except those inside ``.staging``."""
    if not root.is_dir():
        return []
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [
            name for name in dirnames if name != ".staging" and not (current / name).is_symlink()
        ]
        found.extend(current / name for name in filenames if name.endswith(".part"))
    return found


def cleanup_partial_files(
    settings: Settings, conn: sqlite3.Connection | None = None
) -> tuple[Removal, ...]:
    """Delete orphaned ``.part`` files and staging entries older than seven days."""
    removals: list[Removal] = []

    for root, reason in (
        (settings.music_dir, "orphan_part"),
        (settings.musicvideos_dir, "orphan_part"),
    ):
        for part in _iter_part_files(root):
            try:
                part.unlink()
            except OSError:
                logger.exception("could not remove partial file", extra={"path": str(part)})
                continue
            removals.append(Removal(part, reason))

    staging = settings.staging_dir
    if staging.is_dir():
        cutoff = time.time() - STAGING_MAX_AGE_S
        for entry in sorted(staging.iterdir()):
            try:
                if entry.stat(follow_symlinks=False).st_mtime >= cutoff:
                    continue
                if entry.is_dir() and not entry.is_symlink():
                    _remove_tree(entry)
                else:
                    entry.unlink(missing_ok=True)
            except OSError:
                logger.exception("could not remove staging entry", extra={"path": str(entry)})
                continue
            removals.append(Removal(entry, "stale_staging"))

    for removal in removals:
        _record_removal(conn, removal)
    return tuple(removals)


def _remove_tree(path: Path) -> None:
    shutil.rmtree(path)
