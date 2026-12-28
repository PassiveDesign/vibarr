"""The track-match rule (VIBARR-17): keep only videos that match a track Lidarr lists.

"Match" is the title and duration gate of :mod:`vibarr.matching`; the confidence floor only
decides whether the video is also linked.  A rule rejection carries ``error_class =
'no_track_match'`` and ``decided_by = 'auto'``, so it is never mistaken for a human decision and
is undone when a later sync brings a matching track.  Placed videos are deleted
in exactly one place, :func:`_delete_placed`, for the rule (:func:`apply_after_sync`) and for the
owner (:func:`delete_for_owner`), and only through :func:`vibarr.storage.remove_owned_file`.

``discovery`` and ``download`` import this module, so it imports them inside functions.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import stat
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal

from vibarr import db, library, matching, storage
from vibarr.config import Settings

if TYPE_CHECKING:
    from vibarr.adapters.oembed import TitleProber

logger = logging.getLogger("vibarr.track_rule")

REASON: Final[str] = "no_track_match"
MESSAGE: Final[str] = "no track Lidarr lists for this artist matches the title and duration"
#: Bulk approval only: the title matches, but a duration is missing.
UNKNOWN_REASON: Final[str] = "track_match_unknown"
UNKNOWN_MESSAGE: Final[str] = "the title matches a track, but a duration is missing"
#: The owner deleted the video.  Never restored by the rule; an approval undoes it.
OWNER_REASON: Final[str] = "owner_deleted"
OWNER_MESSAGE: Final[str] = "you deleted this video; approve it to download it again"

Verdict = Literal["match", "unknown", "none"]

_WAITING: Final[tuple[str, ...]] = ("discovered", "queued", "failed")

#: Per-video files Vibarr writes beside a placed video.  Folder and show art is shared: not listed.
SIDECAR_SUFFIXES: Final[tuple[str, ...]] = (
    ".nfo",
    ".jpg",
    "-fanart.jpg",
    "-thumb.jpg",
    ".info.json",
    ".description",
)
#: Sidecars that contain the video id: deleted only when they name this video.
_NAMED_SUFFIXES: Final[frozenset[str]] = frozenset({".nfo", ".info.json"})


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def bulk_skip_reason(
    settings: Settings, conn: sqlite3.Connection, evaluator: Evaluator, video_id: str
) -> str | None:
    """Why a bulk approval must leave this video for a human, or ``None``.

    A single Approve is a decision about one video and overrides the rule.  A bulk approval is
    not, so it approves only what the rule would let through at the download claim.
    """
    if not settings.require_track_match or human_decided(conn, video_id):
        return None
    verdict = evaluator.evaluate(video_id).verdict
    if verdict == "match":
        return None
    return UNKNOWN_REASON if verdict == "unknown" else REASON


def _reject_candidates(
    conn: sqlite3.Connection, video_id: str, now: str, *, decided_by: str = "auto"
) -> None:
    """Reject the video for every artist; the rule leaves rows a human decided alone."""
    conn.execute(
        "UPDATE candidate SET status = 'rejected', track_ref_id = NULL, decided_at = ?, "
        "decided_by = ?, updated_at = ? "
        "WHERE video_id = ? AND (? = 'user' OR COALESCE(decided_by, '') <> 'user')",
        (now, decided_by, now, video_id, decided_by),
    )


def _reject(conn: sqlite3.Connection, video_id: str, statuses: Sequence[str]) -> bool:
    """Reject a video that has no file; False when its status is not one of ``statuses``."""
    from vibarr import download

    now = _now()
    marks = ", ".join("?" for _ in statuses)
    with db.transaction(conn):
        cursor = conn.execute(
            "UPDATE video SET status = 'rejected', decision = 'rejected', track_ref_id = NULL, "
            "match_confidence = NULL, error_class = ?, error_message = ?, failed_at = NULL, "
            f"updated_at = ? WHERE video_id = ? AND status IN ({marks})",
            (REASON, MESSAGE, now, video_id, *statuses),
        )
        if cursor.rowcount == 0:
            return False
        _reject_candidates(conn, video_id, now)
        cancelled = download.cancel_refused_download_jobs(conn, video_id, error=MESSAGE)
        storage.record_event(
            conn,
            kind="candidate_rejected",
            artist_id=None,
            video_id=video_id,
            payload={"reason": REASON, "cancelled_jobs": cancelled},
        )
    logger.info(
        "video rejected: no track match",
        extra={"event": "candidate_rejected", "video_id": video_id, "reason": REASON},
    )
    return True


def refuse_download(settings: Settings, conn: sqlite3.Connection, video_id: str) -> bool:
    """Reject a claimed video the rule does not allow; True when it was rejected."""
    if not settings.require_track_match or human_decided(conn, video_id):
        return False
    row = conn.execute("SELECT path FROM video WHERE video_id = ?", (video_id,)).fetchone()
    if row is None or (row["path"] and Path(str(row["path"])).is_file()):
        return False
    if Evaluator(settings, conn).evaluate(video_id).verdict == "match":
        return False
    return _reject(conn, video_id, (*_WAITING, "downloading"))


@dataclass(frozen=True, slots=True)
class RuleReport:
    """What one pass changed."""

    rejected: int = 0
    restored: int = 0
    deleted: int = 0


def apply_after_sync(
    settings: Settings,
    conn: sqlite3.Connection,
    synced: frozenset[int],
    trusted: frozenset[int],
    *,
    prober: TitleProber | None = None,
) -> RuleReport:
    """Restore for every ``synced`` artist; reject and delete only for ``trusted`` ones.

    ``synced`` artists had their tracks imported in this run.  ``trusted`` is the subset whose
    Lidarr track list is known to be complete.
    """
    if not settings.require_track_match or not synced:
        return RuleReport()
    evaluator = Evaluator(settings, conn)
    counts: Counter[str] = Counter()
    for video_id in _videos_to_check(conn, synced, trusted):
        try:
            counts[_apply_one(settings, conn, evaluator, trusted, video_id, prober)] += 1
        except (OSError, sqlite3.Error):
            logger.exception(
                "track rule failed for a video",
                extra={"event": "track_rule_failed", "video_id": video_id},
            )
    report = RuleReport(counts["rejected"], counts["restored"], counts["deleted"])
    logger.info(
        "track rule applied",
        extra={
            "event": "track_rule_applied",
            "artists": len(synced),
            "trusted_artists": len(trusted),
            "rejected": report.rejected,
            "restored": report.restored,
            "deleted": report.deleted,
        },
    )
    return report


def _videos_to_check(
    conn: sqlite3.Connection, synced: frozenset[int], trusted: frozenset[int]
) -> list[str]:
    """Rule-rejected videos of every synced artist, plus the open and placed ones of trusted."""
    found: set[str] = set()
    for artist_id in synced:
        rows = conn.execute(
            "SELECT v.video_id FROM video v WHERE ((v.status = 'rejected' AND v.error_class = ?) "
            "OR (? AND v.status IN ('discovered', 'queued', 'failed', 'downloaded', 'unlinked'))) "
            "AND v.video_id IN (SELECT video_id FROM video WHERE artist_id = ? "
            "UNION SELECT video_id FROM candidate WHERE artist_id = ?)",
            (REASON, artist_id in trusted, artist_id, artist_id),
        ).fetchall()
        found.update(str(row["video_id"]) for row in rows)
    return sorted(found)


RuleAction = Literal["keep", "reject", "delete"]


def _rule_action(row: sqlite3.Row, evaluation: Evaluation, trusted: frozenset[int]) -> RuleAction:
    """What the rule does with an open or placed video that no human decided."""
    if evaluation.verdict == "match":
        return "keep"
    # Every artist this video was found for must have a complete list.
    if not evaluation.lidarr_artists | {int(row["artist_id"])} <= trusted:
        return "keep"
    if library.is_obtained({"status": row["status"], "path": row["path"]}):
        return "keep" if evaluation.verdict == "unknown" else "delete"
    return "reject"


@dataclass(frozen=True, slots=True)
class RuleItem:
    """One video the rule would act on; ``file`` is relative to the share, never absolute."""

    video_id: str
    title: str
    artist_id: int
    artist: str
    file: str | None
    size_bytes: int | None

    def as_dict(self) -> dict[str, object]:
        return {
            "video_id": self.video_id,
            "title": self.title,
            "artist_id": self.artist_id,
            "artist": self.artist,
            "file": self.file,
            "size_bytes": self.size_bytes,
        }


@dataclass(frozen=True, slots=True)
class RulePreview:
    """What the next complete sync would delete and reject."""

    deletes: tuple[RuleItem, ...]
    rejects: tuple[RuleItem, ...]
    files_kept: int

    @property
    def size_bytes(self) -> int:
        """The sum of the known sizes of the files to delete."""
        return sum(item.size_bytes or 0 for item in self.deletes)

    def as_dict(self) -> dict[str, object]:
        return {
            "deletes": [item.as_dict() for item in self.deletes],
            "rejects": [item.as_dict() for item in self.rejects],
            "files_kept": self.files_kept,
            "size_bytes": self.size_bytes,
        }


def _share_name(settings: Settings, path: Path) -> str:
    if storage.is_within(settings.musicvideos_dir, path):
        try:
            return path.relative_to(settings.musicvideos_dir).as_posix()
        except ValueError:  # the share was reached through a symlink
            return path.name
    return path.name


def preview_rule(settings: Settings, conn: sqlite3.Connection) -> RulePreview:
    """What :func:`apply_after_sync` would do if every artist's sync were complete.

    Writes nothing.
    """
    trusted = frozenset(
        int(row["id"])
        for row in conn.execute("SELECT id FROM artist WHERE lidarr_artist_id IS NOT NULL")
    )
    rows = conn.execute(
        "SELECT v.video_id, v.artist_id, v.title, v.status, v.path, v.size_bytes, "
        "a.name AS artist_name FROM video v JOIN artist a ON a.id = v.artist_id "
        "WHERE v.status IN ('discovered', 'queued', 'failed', 'downloaded', 'unlinked') "
        "ORDER BY a.name COLLATE NOCASE, v.title, v.video_id"
    ).fetchall()
    evaluator = Evaluator(settings, conn)
    deletes: list[RuleItem] = []
    rejects: list[RuleItem] = []
    files_kept = 0
    for row in rows:
        video_id = str(row["video_id"])
        if human_decided(conn, video_id):
            continue
        action = _rule_action(row, evaluator.evaluate(video_id), trusted)
        if action == "keep":
            continue
        path = Path(str(row["path"])) if row["path"] else None
        # The share may be back at the next sync, so an unavailable one still counts.
        if (
            action == "delete"
            and path is not None
            and _keep_reason(settings, conn, video_id, path) not in (None, "share_unavailable")
        ):
            files_kept += 1
            continue
        item = RuleItem(
            video_id=video_id,
            title=str(row["title"]),
            artist_id=int(row["artist_id"]),
            artist=str(row["artist_name"]),
            file=_share_name(settings, path) if path is not None else None,
            size_bytes=int(row["size_bytes"]) if row["size_bytes"] is not None else None,
        )
        (deletes if action == "delete" else rejects).append(item)
    return RulePreview(tuple(deletes), tuple(rejects), files_kept)


def _apply_one(
    settings: Settings,
    conn: sqlite3.Connection,
    evaluator: Evaluator,
    trusted: frozenset[int],
    video_id: str,
    prober: TitleProber | None,
) -> str:
    """Apply the rule to one video: ``kept``, ``rejected``, ``restored`` or ``deleted``."""
    row = conn.execute(
        "SELECT v.video_id, v.artist_id, v.title, v.status, v.path, a.name AS artist_name "
        "FROM video v JOIN artist a ON a.id = v.artist_id WHERE v.video_id = ?",
        (video_id,),
    ).fetchone()
    if row is None or human_decided(conn, video_id):
        return "kept"
    evaluation = evaluator.evaluate(video_id)
    if str(row["status"]) == "rejected":
        # Deletes nothing, so it does not need a complete track list.
        return _restore(settings, conn, evaluation, video_id, prober)
    action = _rule_action(row, evaluation, trusted)
    if action == "keep":
        return "kept"
    if action == "delete":
        return "deleted" if _delete(settings, conn, row) else "kept"
    return "rejected" if _reject(conn, video_id, _WAITING) else "kept"


def _restore(
    settings: Settings,
    conn: sqlite3.Connection,
    evaluation: Evaluation,
    video_id: str,
    prober: TitleProber | None,
) -> str:
    """Send a rule-rejected video that now matches through scoring and screening again."""
    from vibarr import discovery

    if evaluation.artist_id is None:
        return "kept"
    decision = discovery.reevaluate_candidate(
        settings, conn, evaluation.artist_id, video_id, prober=prober
    )
    if decision is None:  # no candidate row to score from: let a human decide
        conn.execute(
            "UPDATE video SET status = 'discovered', decision = NULL, error_class = NULL, "
            "error_message = NULL, updated_at = ? WHERE video_id = ?",
            (_now(), video_id),
        )
    return "kept" if decision == "rejected" else "restored"


def _keep_reason(
    settings: Settings, conn: sqlite3.Connection, video_id: str, path: Path
) -> str | None:
    """Why this placed file must stay, or ``None`` when it may be deleted."""
    if not storage.is_within(settings.musicvideos_dir, path):
        return "outside_share"
    if path.suffix != ".mp4" or path.is_symlink() or (path.exists() and not path.is_file()):
        return "not_a_vibarr_video"
    if not path.parent.is_dir():
        return "share_unavailable"
    shared = conn.execute(
        "SELECT 1 FROM video WHERE path = ? AND video_id <> ? LIMIT 1", (str(path), video_id)
    ).fetchone()
    return "path_shared" if shared is not None else None


def _names_video(path: Path, video_id: str) -> bool:
    try:
        return video_id.encode("utf-8") in path.read_bytes()
    except OSError:
        return False


def _sidecars(path: Path, video_id: str) -> list[Path]:
    found: list[Path] = []
    for suffix in SIDECAR_SUFFIXES:
        sidecar = path.with_name(path.stem + suffix)
        if sidecar.is_symlink() or not sidecar.is_file():
            continue
        if suffix in _NAMED_SUFFIXES and not _names_video(sidecar, video_id):
            continue
        found.append(sidecar)
    return found


def _album_links(conn: sqlite3.Connection, path: Path, video_id: str) -> list[Path]:
    """Symlinks Vibarr recorded for this video that still point at ``path`` (symlink mode)."""
    rows = conn.execute(
        "SELECT DISTINCT json_extract(payload_json, '$.link_path') AS link FROM event "
        "WHERE video_id = ? AND kind = 'symlink_created'",
        (video_id,),
    ).fetchall()
    links = [Path(str(row["link"])) for row in rows if row["link"]]
    return [link for link in links if link.is_symlink() and link.parent / os.readlink(link) == path]


@dataclass(frozen=True, slots=True)
class DeletedFile:
    """One file of a video; ``file`` is relative to the share, or a bare name outside it."""

    file: str
    size_bytes: int

    def as_dict(self) -> dict[str, object]:
        return {"file": self.file, "size_bytes": self.size_bytes}


@dataclass(frozen=True, slots=True)
class Deletion:
    """The files a deletion removed (or would remove), and why it stopped, if it did."""

    files: tuple[DeletedFile, ...] = ()
    #: A guard refused: nothing was touched.
    keep_reason: str | None = None
    #: This file could not be removed: ``files`` are gone, the row is unchanged.
    failed: str | None = None

    @property
    def done(self) -> bool:
        return self.keep_reason is None and self.failed is None

    @property
    def bytes_freed(self) -> int:
        return sum(item.size_bytes for item in self.files)


@dataclass(frozen=True, slots=True)
class _Cause:
    """Who deletes a placed video, and how that is recorded."""

    reason: str
    message: str
    decided_by: str
    event: str
    log: str
    actor: str | None = None


_RULE: Final = _Cause(
    reason=REASON,
    message=MESSAGE,
    decided_by="auto",
    event="track_rule_deleted",
    log="deleted a video that matches no Lidarr track",
)


def _details(row: sqlite3.Row) -> dict[str, str]:
    return {
        "artist": str(row["artist_name"]),
        "title": str(row["title"]),
        "path": str(row["path"]),
    }


def _describe(settings: Settings, path: Path) -> DeletedFile | None:
    """The name and size of a file, or ``None`` when there is none.  A link frees nothing."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    size = 0 if stat.S_ISLNK(info.st_mode) else info.st_size
    return DeletedFile(_share_name(settings, path), size)


def plan_deletion(settings: Settings, conn: sqlite3.Connection, row: sqlite3.Row) -> Deletion:
    """What :func:`delete_for_owner` would remove now.  Writes nothing."""
    video_id, path = str(row["video_id"]), Path(str(row["path"]))
    keep = _keep_reason(settings, conn, video_id, path)
    if keep is not None:
        return Deletion(keep_reason=keep)
    targets = (*_album_links(conn, path, video_id), *_sidecars(path, video_id), path)
    described = (_describe(settings, target) for target in targets)
    return Deletion(tuple(item for item in described if item is not None))


def _delete_placed(
    settings: Settings, conn: sqlite3.Connection, row: sqlite3.Row, cause: _Cause
) -> Deletion:
    """Delete one placed video with its own sidecars, then mark the row.

    The video goes last and the row after it, so an interrupted run is finished by the next one.
    """
    from vibarr import download

    video_id, artist_id = str(row["video_id"]), int(row["artist_id"])
    path = Path(str(row["path"]))
    details = _details(row)
    keep = _keep_reason(settings, conn, video_id, path)
    if keep is not None:
        return Deletion(keep_reason=keep)
    sidecars = _sidecars(path, video_id)
    removed: list[DeletedFile] = []
    for target in (*_album_links(conn, path, video_id), *sidecars, path):
        described = _describe(settings, target)
        removal = storage.remove_owned_file(
            settings, conn, target, reason=cause.reason, artist_id=artist_id, video_id=video_id
        )
        if not removal.deleted:
            return Deletion(tuple(removed), failed=_share_name(settings, target))
        if described is not None:  # it was already gone: not something this run deleted
            removed.append(described)
    deletion = Deletion(tuple(removed))
    archive_removed = download.remove_from_archive(settings.archive_path, video_id)
    payload: dict[str, object] = {
        "reason": cause.reason,
        **details,
        "sidecars": [str(item) for item in sidecars],
        "archive_removed": archive_removed,
    }
    if cause.actor is not None:
        payload.update(actor=cause.actor, bytes_freed=deletion.bytes_freed)
    now = _now()
    with db.transaction(conn):
        conn.execute(
            "UPDATE video SET status = 'rejected', decision = 'rejected', track_ref_id = NULL, "
            "match_confidence = NULL, path = NULL, size_bytes = NULL, quality = NULL, "
            "error_class = ?, error_message = ?, updated_at = ? WHERE video_id = ?",
            (cause.reason, cause.message, now, video_id),
        )
        _reject_candidates(conn, video_id, now, decided_by=cause.decided_by)
        download.cancel_refused_download_jobs(conn, video_id, error=cause.message)
        storage.record_event(
            conn, kind=cause.event, artist_id=artist_id, video_id=video_id, payload=payload
        )
    logger.warning(cause.log, extra={"event": cause.event, "video_id": video_id, **details})
    return deletion


def _delete(settings: Settings, conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """Delete one placed video the rule does not allow; False when it was kept."""
    deletion = _delete_placed(settings, conn, row, _RULE)
    if deletion.keep_reason is not None:
        logger.warning(
            "unmatched video kept",
            extra={
                "event": "track_rule_kept",
                "video_id": str(row["video_id"]),
                "reason": deletion.keep_reason,
                **_details(row),
            },
        )
    return deletion.done


def delete_for_owner(
    settings: Settings, conn: sqlite3.Connection, row: sqlite3.Row, *, actor: str
) -> Deletion:
    """Delete one placed video on request: a human rejection for every artist sharing it."""
    cause = _Cause(
        reason=OWNER_REASON,
        message=OWNER_MESSAGE,
        decided_by="user",
        event="video_deleted",
        log="deleted a video on request",
        actor=actor,
    )
    return _delete_placed(settings, conn, row, cause)
