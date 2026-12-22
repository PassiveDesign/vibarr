"""Atomic file placement, staging cleanup and Vibarr's own-file deletion rules.

Every byte the application produces is written through :func:`atomic_write` or
:func:`atomic_copy`: the payload is written to a unique ``.vibarr-<random>.part`` temp name in
the *target* directory (same filesystem as the final path), fsynced, atomically renamed, then
the directory is fsynced.  A final path is never written in place, so a crash leaves a temp
file at worst — never a truncated video.

Startup cleanup removes orphaned ``.vibarr-*.part`` temps older than :data:`PART_MIN_AGE_S`
from the music and music-videos trees, and staging entries older than seven days.  Other
programs' ``*.part`` files are left alone.  In-flight ``.part`` files inside ``.staging`` are
kept on purpose: yt-dlp resumes them after a mid-queue restart (ASSUMPTIONS #7).  Every removal
is logged and, when a connection is supplied, recorded as an ``event`` row.

**Deletion is opt-in and confined to files Vibarr created.**  Two kinds of file qualify, and
nothing else: anything inside ``musicvideos`` / ``.staging`` (trees the tool creates), and a
temp carrying Vibarr's marked name anywhere — which is why the startup cleanup may sweep those
out of the operator's album directories.  An album directory inside the music share is never
ours, so deleting a *placed video* there is refused and the refusal is logged with its inputs.
A *relink move* may remove a video Vibarr itself placed (the row points at it) — the one placed
file the tool is unambiguously allowed to delete, and it is logged with both paths.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from vibarr.config import Settings

logger = logging.getLogger("vibarr.storage")

STAGING_MAX_AGE_S: Final[int] = 7 * 24 * 60 * 60

#: Copy chunk for placement; large enough that 1080p files move without syscall churn.
COPY_CHUNK: Final[int] = 1024 * 1024

#: Every temp file Vibarr writes beside a final path: ``.vibarr-<8 random chars>.part``.
PART_PREFIX: Final[str] = ".vibarr-"
PART_SUFFIX: Final[str] = ".part"
_PART_RE: Final[re.Pattern[str]] = re.compile(r"\.vibarr-[a-z0-9_]{8}\.part")

#: A younger temp may belong to a placement still running in another process.
PART_MIN_AGE_S: Final[int] = 60 * 60


def is_vibarr_part(name: str) -> bool:
    """True for a temp name produced by :func:`atomic_write` / :func:`atomic_copy`."""
    return _PART_RE.fullmatch(name) is not None


@dataclass(frozen=True, slots=True)
class Removal:
    """One file or directory removed by :func:`cleanup_partial_files`."""

    path: Path
    reason: str


@dataclass(frozen=True, slots=True)
class Placement:
    """The result of placing one video file."""

    mode: str
    final_path: Path
    created: bool
    link_path: Path | None = None


@dataclass(frozen=True, slots=True)
class RemoveResult:
    """Outcome of a deletion request; ``deleted`` is false when the rule refused it."""

    path: Path
    deleted: bool
    reason: str


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _job_id() -> int | None:
    from vibarr.log import current_job_id

    raw = current_job_id()
    return int(raw) if raw.isdigit() else None


def record_event(
    conn: sqlite3.Connection,
    *,
    kind: str,
    artist_id: int | None,
    video_id: str | None,
    payload: dict[str, object],
) -> None:
    """Insert an ``event`` row (audit trail for every naming/placement decision)."""
    conn.execute(
        "INSERT INTO event (ts, kind, artist_id, video_id, job_id, payload_json) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            _now(),
            kind,
            artist_id,
            video_id,
            _job_id(),
            json.dumps(payload, ensure_ascii=False, default=str),
        ),
    )


def _fsync_dir(directory: Path) -> None:
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def atomic_write(path: Path, data: bytes | str, *, mode: int = 0o644) -> Path:
    """Write ``data`` to ``path`` atomically; return the final path.

    Each write gets its own ``.vibarr-<random>.part`` temp name in the target's directory
    (``tempfile.mkstemp`` opens it ``O_EXCL``), so two concurrent writers to the same target
    never share a temp file.  The temp file is removed on any failure; ``os.replace`` is the
    only exposure of the final path.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = data.encode("utf-8") if isinstance(data, str) else data
    fd, tmp_name = tempfile.mkstemp(prefix=PART_PREFIX, suffix=PART_SUFFIX, dir=path.parent)
    part = Path(tmp_name)

    try:
        try:
            with os.fdopen(fd, "wb", closefd=True) as handle:
                os.fchmod(handle.fileno(), mode)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(part, path)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        _fsync_dir(path.parent)
    finally:
        part.unlink(missing_ok=True)
    return path


def _fsync_file(path: Path) -> None:
    with path.open("r+b") as handle:
        os.fsync(handle.fileno())


def atomic_copy(
    source: Path,
    target: Path,
    *,
    mode: int = 0o644,
    finish: Callable[[Path], bool] | None = None,
) -> bool:
    """Copy ``source`` to ``target`` through a unique ``.vibarr-*.part`` + ``os.replace``.

    Returns ``True`` when ``target`` already existed (the placement replaced a file), which is
    what the sweep reports as *changed* rather than *new*.

    ``finish`` may edit the temp file (embedding tags) before it is exposed.  When it returns
    ``False`` the temp is copied again from ``source``, so a half-done edit is never placed.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    existed = target.exists()
    fd, tmp_name = tempfile.mkstemp(prefix=PART_PREFIX, suffix=PART_SUFFIX, dir=target.parent)
    part = Path(tmp_name)
    try:
        try:
            with os.fdopen(fd, "wb", closefd=True) as writer, source.open("rb") as reader:
                os.fchmod(writer.fileno(), mode)
                shutil.copyfileobj(reader, writer, COPY_CHUNK)
                writer.flush()
                os.fsync(writer.fileno())
            if finish is not None:
                if not finish(part):
                    shutil.copyfile(source, part)
                _fsync_file(part)
            os.replace(part, target)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        _fsync_dir(target.parent)
    finally:
        part.unlink(missing_ok=True)
    return existed


def place_file(source: Path, target: Path, *, finish: Callable[[Path], bool] | None = None) -> bool:
    """Place ``source`` at ``target`` atomically; returns whether ``target`` pre-existed."""
    return atomic_copy(source, target, finish=finish)


def is_within(root: Path, path: Path) -> bool:
    """True when ``path`` equals or lives under ``root``, after resolving symlinks and ``..``.

    Both sides are resolved, so a link or ``..`` that leads out of ``root`` is refused.  This
    check guards deletes, renames and writes: do not replace it with a lexical comparison.
    """
    try:
        return path.resolve(strict=False).is_relative_to(root.resolve(strict=False))
    except OSError:
        return False


def owned_root(settings: Settings) -> Path:
    """The one directory tree Vibarr creates and therefore may delete inside of."""
    return settings.musicvideos_dir


def _deletion_rule(settings: Settings, path: Path) -> str | None:
    """Why ``path`` may be deleted: ``partial``, ``owned`` — or ``None`` (refuse)."""
    if is_vibarr_part(path.name):
        return "partial"
    if is_within(settings.musicvideos_dir, path) or is_within(settings.staging_dir, path):
        return "owned"
    return None


def remove_owned_file(
    settings: Settings,
    conn: sqlite3.Connection | None,
    path: Path,
    *,
    reason: str,
    artist_id: int | None = None,
    video_id: str | None = None,
) -> RemoveResult:
    """Delete ``path`` only inside Vibarr-owned directories; log refusals with their inputs."""
    rule = _deletion_rule(settings, path)
    if rule is None:
        logger.warning(
            "refusing to delete outside a Vibarr-owned directory",
            extra={
                "event": "file_removed",
                "path": str(path),
                "reason": reason,
                "refused": True,
            },
        )
        if conn is not None:
            record_event(
                conn,
                kind="file_removed",
                artist_id=artist_id,
                video_id=video_id,
                payload={"path": str(path), "reason": reason, "refused": True},
            )
        return RemoveResult(path=path, deleted=False, reason=f"refused:{reason}")
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.exception("could not remove file", extra={"path": str(path)})
        return RemoveResult(path=path, deleted=False, reason=f"failed:{reason}")
    logger.info(
        "removed file",
        extra={"event": "file_removed", "path": str(path), "reason": reason, "rule": rule},
    )
    if conn is not None:
        record_event(
            conn,
            kind="file_removed",
            artist_id=artist_id,
            video_id=video_id,
            payload={"path": str(path), "reason": reason, "deleted": True, "rule": rule},
        )
    return RemoveResult(path=path, deleted=True, reason=reason)


def move_placed_file(
    settings: Settings,
    conn: sqlite3.Connection,
    source: Path,
    target: Path,
    *,
    artist_id: int | None,
    video_id: str,
    reason: str = "relink",
) -> bool:
    """Move a file Vibarr placed earlier (relink): copy atomically, then drop the old one.

    The source is a file this application created — the row points at it — so removing it is
    allowed even inside an album directory; both paths are logged with the ``job_id``.
    """
    existed = atomic_copy(source, target)
    if source != target:
        record_event(
            conn,
            kind="file_removed",
            artist_id=artist_id,
            video_id=video_id,
            payload={"path": str(source), "reason": reason, "moved_to": str(target)},
        )
        try:
            source.unlink(missing_ok=True)
        except OSError:
            logger.exception("could not remove pre-move source", extra={"path": str(source)})
    return existed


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
    conn.execute(
        "INSERT INTO event (ts, kind, payload_json) VALUES (?, 'file_removed', ?)",
        (_now(), payload),
    )


def _iter_part_files(root: Path, *, cutoff: float) -> list[Path]:
    """Vibarr's own temps under ``root`` modified before ``cutoff``, except in ``.staging``."""
    if not root.is_dir():
        return []
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [
            name for name in dirnames if name != ".staging" and not (current / name).is_symlink()
        ]
        for name in filenames:
            if not is_vibarr_part(name):
                continue
            try:
                modified = (current / name).stat(follow_symlinks=False).st_mtime
            except OSError:
                continue
            if modified < cutoff:
                found.append(current / name)
    return found


def cleanup_partial_files(
    settings: Settings, conn: sqlite3.Connection | None = None
) -> tuple[Removal, ...]:
    """Delete orphaned ``.vibarr-*.part`` temps and staging entries older than seven days.

    A temp younger than :data:`PART_MIN_AGE_S` is kept.  Everything goes through
    :func:`remove_owned_file`, so each removal is logged and recorded as an ``event`` row with
    the rule that allowed it.
    """
    removals: list[Removal] = []

    for root, reason in (
        (settings.music_dir, "orphan_part"),
        (settings.musicvideos_dir, "orphan_part"),
    ):
        for part in _iter_part_files(root, cutoff=time.time() - PART_MIN_AGE_S):
            result = remove_owned_file(settings, conn, part, reason=reason)
            if result.deleted:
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
                    removals.append(Removal(entry, "stale_staging"))
                    _record_removal(conn, Removal(entry, "stale_staging"))
                    continue
            except OSError:
                logger.exception("could not remove staging entry", extra={"path": str(entry)})
                continue
            result = remove_owned_file(settings, conn, entry, reason="stale_staging")
            if result.deleted:
                removals.append(Removal(entry, "stale_staging"))

    return tuple(removals)


def _remove_tree(path: Path) -> None:
    shutil.rmtree(path)
