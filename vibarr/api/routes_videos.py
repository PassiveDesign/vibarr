"""Video API: the review queue, approve/reject and the ``relink`` remedy (plan §M2.4).

Every route sits behind ``X-Api-Key``.  The response for one video is deliberately
explainable: the score, the full ``signals_json`` breakdown, the thumbnail, the linked track
and its confidence, plus the candidate row it came from — the review queue renders exactly
that.

``POST /api/videos/{id}/relink`` is the brief's "link to track" action for unlinked videos:
it validates that the track belongs to the *same* artist, sets the link, recomputes
``match_confidence`` and writes a ``video_relinked`` event with old/new ids and the actor.  It
never touches a file — moving an already-placed unlinked file is the M3 placement engine's
job under the atomic rule (plan §M2.4 / ASSUMPTIONS #27).

Bulk approval (:func:`plan_bulk_approval`, :func:`approve_pending`) approves every pending video
of a review filter as single Approve does, but leaves those the track-match rule would refuse.
:func:`plan_selected_approval` and :func:`approve_selected` do the same for an exact list of ids.
Bulk rejection (:func:`plan_bulk_rejection`, :func:`plan_selected_rejection`) takes every pending
video of the set: the track-match rule is no reason to keep one.

Deletion (:func:`delete_video`) removes one placed video through the same code as the track-match
rule and records it as a human rejection.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict

from vibarr import content, db, library, matching, plex_refresh, track_rule, worker
from vibarr import download as download_engine
from vibarr.api.deps import get_db, get_settings, require_api_key
from vibarr.api.routes_artists import VIDEO_STATUSES, _artist_row
from vibarr.config import Settings
from vibarr.discovery import record_event

router = APIRouter(prefix="/api", dependencies=[Depends(require_api_key)])
logger = logging.getLogger("vibarr.api.videos")

_VIDEO_SELECT = (
    "SELECT v.*, a.name AS artist_name, t.title AS track_title, "
    "c.id AS candidate_id, c.status AS candidate_status, c.score AS candidate_score, "
    "c.source AS candidate_source, c.channel_role AS candidate_channel_role, "
    "c.views AS candidate_views "
    "FROM video v "
    "JOIN artist a ON a.id = v.artist_id "
    "LEFT JOIN track_ref t ON t.id = v.track_ref_id "
    "LEFT JOIN candidate c ON c.artist_id = v.artist_id AND c.video_id = v.video_id "
)


class ApproveAllRequest(BaseModel):
    """The review filter, and the token of the dry run being confirmed."""

    model_config = ConfigDict(extra="forbid")

    content_class: str | None = None
    artist_id: int | None = None
    confirm: str | None = None


class RelinkRequest(BaseModel):
    """Body of the relink action: the track this video belongs to."""

    model_config = ConfigDict(extra="forbid")

    track_ref_id: int


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _decode_signals(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        decoded = json.loads(raw)
    except ValueError:
        return None
    return cast("dict[str, object]", decoded) if isinstance(decoded, dict) else None


def video_payload(row: sqlite3.Row) -> dict[str, object]:
    """JSON shape shared by ``GET /api/videos`` and the UI pages."""
    candidate: dict[str, object] | None = None
    if row["candidate_id"] is not None:
        candidate = {
            "id": int(row["candidate_id"]),
            "status": str(row["candidate_status"]),
            "score": int(row["candidate_score"]),
            "source": str(row["candidate_source"]),
            "channel_role": (
                str(row["candidate_channel_role"])
                if row["candidate_channel_role"] is not None
                else None
            ),
            "views": int(row["candidate_views"]) if row["candidate_views"] is not None else None,
        }
    track_ref_id = int(row["track_ref_id"]) if row["track_ref_id"] is not None else None
    return {
        "video_id": str(row["video_id"]),
        "artist_id": int(row["artist_id"]),
        "artist": str(row["artist_name"]),
        "title": str(row["title"]),
        "song_title": str(row["song_title"]) if row["song_title"] is not None else None,
        "album": str(row["album"]) if row["album"] is not None else None,
        "year": int(row["year"]) if row["year"] is not None else None,
        "duration_s": int(row["duration_s"]) if row["duration_s"] is not None else None,
        "published_at": (str(row["published_at"]) if row["published_at"] is not None else None),
        "views": int(row["views"]) if row["views"] is not None else None,
        "thumb_url": str(row["thumb_url"]) if row["thumb_url"] is not None else None,
        "channel_id": str(row["channel_id"]) if row["channel_id"] is not None else None,
        "status": str(row["status"]),
        "score": int(row["score"]) if row["score"] is not None else None,
        "decision": str(row["decision"]) if row["decision"] is not None else None,
        "match_confidence": (
            float(row["match_confidence"]) if row["match_confidence"] is not None else None
        ),
        "version_note": str(row["version_note"]) if row["version_note"] is not None else None,
        "track_ref_id": track_ref_id,
        "track_title": str(row["track_title"]) if row["track_title"] is not None else None,
        "unlinked": track_ref_id is None,
        "path": str(row["path"]) if row["path"] is not None else None,
        "size_bytes": int(row["size_bytes"]) if row["size_bytes"] is not None else None,
        "quality": str(row["quality"]) if row["quality"] is not None else None,
        "yt_dlp_version": (
            str(row["yt_dlp_version"]) if row["yt_dlp_version"] is not None else None
        ),
        "downloaded_at": (str(row["downloaded_at"]) if row["downloaded_at"] is not None else None),
        "error_class": str(row["error_class"]) if row["error_class"] is not None else None,
        "error_message": (str(row["error_message"]) if row["error_message"] is not None else None),
        "failed_at": str(row["failed_at"]) if row["failed_at"] is not None else None,
        "failure_count": int(row["failure_count"]) if row["failure_count"] is not None else 0,
        "ignored_at": str(row["ignored_at"]) if row["ignored_at"] is not None else None,
        "content_type": str(row["content_type"]),
        "content_class": str(row["content_class"]) if row["content_class"] is not None else None,
        "signals": _decode_signals(row["signals_json"]),
        "candidate": candidate,
    }


def video_row(conn: sqlite3.Connection, video_id: str) -> sqlite3.Row:
    """One joined video row or a 404."""
    row = conn.execute(f"{_VIDEO_SELECT} WHERE v.video_id = ?", (video_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="video not found")
    return cast(sqlite3.Row, row)


def _decide(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    decision: str,
    actor: str,
) -> dict[str, object]:
    """Apply an approve/reject decision to the video and its candidate row."""
    with db.transaction(conn):
        _apply_decision(conn, row, decision=decision, actor=actor)
    return video_payload(video_row(conn, str(row["video_id"])))


def _apply_decision(
    conn: sqlite3.Connection, row: sqlite3.Row, *, decision: str, actor: str
) -> None:
    """Write one approve/reject decision.  The caller holds the transaction."""
    now = _now()
    video_id = str(row["video_id"])
    new_status = "discovered" if decision == "approved" else "rejected"
    # A human decision replaces the track-match rule's reason; an approval also undoes a deletion.
    replaced = track_rule.OWNER_REASON if decision == "approved" else track_rule.REASON
    conn.execute(
        "UPDATE video AS v SET decision = ?, status = CASE WHEN v.status = 'downloaded' "
        f"OR {library.OBTAINED_SQL} THEN v.status ELSE ? END, "
        "error_message = CASE WHEN v.error_class IN (?, ?) THEN NULL ELSE v.error_message END, "
        "error_class = CASE WHEN v.error_class IN (?, ?) THEN NULL ELSE v.error_class END, "
        "updated_at = ? WHERE v.video_id = ?",
        (
            decision,
            new_status,
            track_rule.REASON,
            replaced,
            track_rule.REASON,
            replaced,
            now,
            video_id,
        ),
    )
    cancelled: dict[str, int] = {}
    if decision == "rejected":
        cancelled["cancelled_jobs"] = download_engine.cancel_refused_download_jobs(
            conn, video_id, error="rejected by operator"
        )
    conn.execute(
        "UPDATE candidate SET status = ?, decided_at = ?, decided_by = ?, updated_at = ? "
        "WHERE artist_id = ? AND video_id = ?",
        # 'user' marks a decision discovery and the track rule must keep, whoever made it.
        (decision, now, "user", now, int(row["artist_id"]), video_id),
    )
    record_event(
        conn,
        kind=f"video_{decision}",
        artist_id=int(row["artist_id"]),
        video_id=video_id,
        payload={
            "actor": actor,
            "previous_status": str(row["status"]),
            "score": int(row["score"]) if row["score"] is not None else None,
            **cancelled,
        },
    )


def approve_video(
    conn: sqlite3.Connection, video_id: str, *, actor: str = "user"
) -> dict[str, object]:
    """Approve one video (also used by the review-queue UI)."""
    return _decide(conn, video_row(conn, video_id), decision="approved", actor=actor)


def reject_video(
    conn: sqlite3.Connection, video_id: str, *, actor: str = "user"
) -> dict[str, object]:
    """Reject one video (also used by the review-queue UI)."""
    return _decide(conn, video_row(conn, video_id), decision="rejected", actor=actor)


NOT_PENDING = "not_pending"
SKIP_MESSAGES: dict[str, str] = {
    track_rule.REASON: track_rule.MESSAGE,
    track_rule.UNKNOWN_REASON: track_rule.UNKNOWN_MESSAGE,
    NOT_PENDING: "it left the review queue before it could be approved",
}


@dataclass(frozen=True, slots=True)
class SkippedVideo:
    """One video a bulk approval leaves in place, and why."""

    video_id: str
    title: str
    artist_id: int
    artist: str
    reason: str

    def as_dict(self) -> dict[str, object]:
        return {
            "video_id": self.video_id,
            "title": self.title,
            "artist_id": self.artist_id,
            "artist": self.artist,
            "reason": self.reason,
            "message": SKIP_MESSAGES[self.reason],
        }


def _skipped(row: sqlite3.Row, reason: str) -> SkippedVideo:
    return SkippedVideo(
        video_id=str(row["video_id"]),
        title=str(row["title"]),
        artist_id=int(row["artist_id"]),
        artist=str(row["artist_name"]),
        reason=reason,
    )


@dataclass(frozen=True, slots=True)
class BulkApprovalPlan:
    """What "Approve all" would do now: the dry run behind the confirmation."""

    ready: tuple[sqlite3.Row, ...]
    skipped: tuple[SkippedVideo, ...]

    @property
    def matched(self) -> int:
        return len(self.ready) + len(self.skipped)

    @property
    def token(self) -> str:
        """Identifies exactly the videos that would be approved."""
        ids = sorted(str(row["video_id"]) for row in self.ready)
        return hashlib.sha256("\n".join(ids).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class BulkApprovalResult:
    """What one "Approve all" did."""

    approved: int
    skipped: tuple[SkippedVideo, ...]


def plan_bulk_approval(
    settings: Settings,
    conn: sqlite3.Connection,
    *,
    class_filter: str | None = None,
    artist_id: int | None = None,
) -> BulkApprovalPlan:
    """Every pending video of the filter, split into ready and skipped.  Writes nothing."""
    _, rows = select_pending(conn, class_filter=class_filter, artist_id=artist_id, limit=-1)
    return _split_pending(settings, conn, rows)


def _split_pending(
    settings: Settings, conn: sqlite3.Connection, rows: list[sqlite3.Row]
) -> BulkApprovalPlan:
    """Pending rows, split into what a bulk approval takes and what it leaves."""
    # Grouped by artist: the report reads better and each artist's titles stay cached.
    rows.sort(key=lambda row: int(row["artist_id"]))
    evaluator = track_rule.Evaluator(settings, conn)
    ready: list[sqlite3.Row] = []
    skipped: list[SkippedVideo] = []
    for row in rows:
        reason = track_rule.bulk_skip_reason(settings, conn, evaluator, str(row["video_id"]))
        if reason is None:
            ready.append(row)
        else:
            skipped.append(_skipped(row, reason))
    return BulkApprovalPlan(tuple(ready), tuple(skipped))


def approve_pending(
    settings: Settings,
    conn: sqlite3.Connection,
    *,
    token: str,
    class_filter: str | None = None,
    artist_id: int | None = None,
    actor: str = "user",
) -> BulkApprovalResult | None:
    """Approve the confirmed videos exactly as single Approve does.

    ``token`` comes from the plan the user confirmed.  ``None`` means the set has changed since:
    nothing was approved and the caller must ask again.
    """
    plan = plan_bulk_approval(settings, conn, class_filter=class_filter, artist_id=artist_id)
    if token != plan.token:
        return None
    return _approve_plan(
        conn, plan, actor=actor, scope={"artist_id": artist_id, "content_class": class_filter}
    )


def _requested_videos(
    conn: sqlite3.Connection, video_ids: Sequence[str]
) -> tuple[list[sqlite3.Row], tuple[SkippedVideo, ...]]:
    """The given videos: those still pending, and those that are not.

    An unknown id is refused.  No ids give nothing, never the whole queue.
    """
    wanted = tuple(dict.fromkeys(video_ids))
    if not wanted:
        return [], ()
    marks = ", ".join("?" for _ in wanted)
    rows = conn.execute(
        f"{_VIDEO_SELECT} WHERE v.video_id IN ({marks}) ORDER BY v.video_id", wanted
    ).fetchall()
    if {str(row["video_id"]) for row in rows} != set(wanted):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="video not found")
    pending: list[sqlite3.Row] = []
    gone: list[SkippedVideo] = []
    for row in rows:
        if row["status"] == "discovered" and row["decision"] is None:
            pending.append(row)
        else:
            gone.append(_skipped(row, NOT_PENDING))
    return pending, tuple(gone)


def plan_selected_approval(
    settings: Settings, conn: sqlite3.Connection, video_ids: Sequence[str]
) -> BulkApprovalPlan:
    """The given videos, split into ready and skipped.  Writes nothing.

    An unknown id is refused.  No ids give an empty plan, never the whole queue.
    """
    pending, gone = _requested_videos(conn, video_ids)
    plan = _split_pending(settings, conn, pending)
    return BulkApprovalPlan(plan.ready, (*plan.skipped, *gone))


def approve_selected(
    settings: Settings,
    conn: sqlite3.Connection,
    video_ids: Sequence[str],
    *,
    token: str,
    actor: str = "user",
) -> BulkApprovalResult | None:
    """Approve the confirmed selection; ``None`` when it changed and nothing was approved."""
    plan = plan_selected_approval(settings, conn, video_ids)
    if token != plan.token:
        return None
    return _approve_plan(conn, plan, actor=actor, scope={"selected": plan.matched})


def _decide_pending(
    conn: sqlite3.Connection, rows: Sequence[sqlite3.Row], *, decision: str, actor: str
) -> tuple[int, tuple[SkippedVideo, ...]]:
    """Decide the rows one transaction each: how many, and those that were decided meanwhile."""
    decided = 0
    gone: list[SkippedVideo] = []
    for row in rows:
        with db.transaction(conn):
            # Read under the write lock: another tab may have decided or ignored it.
            current = conn.execute(
                f"{_VIDEO_SELECT} WHERE v.video_id = ? AND v.status = 'discovered' "
                "AND v.decision IS NULL",
                (str(row["video_id"]),),
            ).fetchone()
            if current is not None:
                _apply_decision(conn, current, decision=decision, actor=actor)
        if current is None:
            gone.append(_skipped(row, NOT_PENDING))
        else:
            decided += 1
    return decided, tuple(gone)


def _approve_plan(
    conn: sqlite3.Connection,
    plan: BulkApprovalPlan,
    *,
    actor: str,
    scope: Mapping[str, object],
) -> BulkApprovalResult:
    """Approve the plan's ready videos one transaction each; ``scope`` goes to the log."""
    approved, gone = _decide_pending(conn, plan.ready, decision="approved", actor=actor)
    skipped = (*plan.skipped, *gone)
    logger.info(
        "bulk approval finished",
        extra={
            "event": "bulk_approved",
            "actor": actor,
            "approved": approved,
            "skipped": len(skipped),
            **scope,
        },
    )
    return BulkApprovalResult(approved, tuple(skipped))


@dataclass(frozen=True, slots=True)
class BulkRejectionPlan:
    """What a bulk reject would do now: the dry run behind the confirmation."""

    ready: tuple[sqlite3.Row, ...]
    skipped: tuple[SkippedVideo, ...] = ()

    @property
    def matched(self) -> int:
        return len(self.ready) + len(self.skipped)

    @property
    def token(self) -> str:
        """Identifies the videos and the action: an approve token never confirms a reject."""
        ids = sorted(str(row["video_id"]) for row in self.ready)
        return hashlib.sha256("\n".join(["reject", *ids]).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class BulkRejectionResult:
    """What one bulk reject did."""

    rejected: int
    skipped: tuple[SkippedVideo, ...]


def plan_bulk_rejection(
    conn: sqlite3.Connection, *, class_filter: str | None = None, artist_id: int | None = None
) -> BulkRejectionPlan:
    """Every pending video of the filter.  Writes nothing."""
    _, rows = select_pending(conn, class_filter=class_filter, artist_id=artist_id, limit=-1)
    return BulkRejectionPlan(tuple(rows))


def plan_selected_rejection(
    conn: sqlite3.Connection, video_ids: Sequence[str]
) -> BulkRejectionPlan:
    """The given videos that are still pending, and those that are not.  Writes nothing."""
    pending, gone = _requested_videos(conn, video_ids)
    return BulkRejectionPlan(tuple(pending), gone)


def reject_pending(
    conn: sqlite3.Connection,
    *,
    token: str,
    class_filter: str | None = None,
    artist_id: int | None = None,
    actor: str = "user",
) -> BulkRejectionResult | None:
    """Reject the confirmed videos; ``None`` when the set changed and nothing was rejected."""
    plan = plan_bulk_rejection(conn, class_filter=class_filter, artist_id=artist_id)
    if token != plan.token:
        return None
    return _reject_plan(
        conn, plan, actor=actor, scope={"artist_id": artist_id, "content_class": class_filter}
    )


def reject_selected(
    conn: sqlite3.Connection, video_ids: Sequence[str], *, token: str, actor: str = "user"
) -> BulkRejectionResult | None:
    """Reject the confirmed selection; ``None`` when it changed and nothing was rejected."""
    plan = plan_selected_rejection(conn, video_ids)
    if token != plan.token:
        return None
    return _reject_plan(conn, plan, actor=actor, scope={"selected": plan.matched})


def _reject_plan(
    conn: sqlite3.Connection,
    plan: BulkRejectionPlan,
    *,
    actor: str,
    scope: Mapping[str, object],
) -> BulkRejectionResult:
    """Reject the plan's ready videos exactly as single Reject does; ``scope`` is logged."""
    rejected, gone = _decide_pending(conn, plan.ready, decision="rejected", actor=actor)
    skipped = (*plan.skipped, *gone)
    logger.info(
        "bulk rejection finished",
        extra={
            "event": "bulk_rejected",
            "actor": actor,
            "rejected": rejected,
            "skipped": len(skipped),
            **scope,
        },
    )
    return BulkRejectionResult(rejected, skipped)


def check_bulk_filter(
    conn: sqlite3.Connection, content_class: str | None, artist_id: int | None
) -> None:
    """Refuse an unknown filter value: it must never widen the filter to everything."""
    if content_class is not None and content_class not in content.CLASSES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"unknown content class {content_class!r}",
        )
    if artist_id is not None:
        _artist_row(conn, artist_id)


def relink_target(conn: sqlite3.Connection, row: sqlite3.Row, track_ref_id: int) -> sqlite3.Row:
    """The track a video is to be linked to, which must be one of the same artist's."""
    track = conn.execute(
        "SELECT id, artist_id, title, title_variants, album_title, album_year, duration_ms "
        "FROM track_ref WHERE id = ?",
        (track_ref_id,),
    ).fetchone()
    if track is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="track not found")
    if int(track["artist_id"]) != int(row["artist_id"]):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="track belongs to a different artist",
        )
    return cast(sqlite3.Row, track)


def relink_video(
    conn: sqlite3.Connection,
    video_id: str,
    track_ref_id: int,
    *,
    actor: str = "user",
    settings: Settings | None = None,
) -> dict[str, object]:
    """Link an unlinked video to a track of the same artist and re-place its file.

    A placed video becomes ``downloaded`` in the same update, so it stays obtained whether or
    not its file moves.  An *already placed* file is then moved from the global layout into the
    inline layout under the atomic rule (§M3.2), so the filename finally matches the track it
    now belongs to.
    """
    row = video_row(conn, video_id)
    track = relink_target(conn, row, track_ref_id)
    duration_ms = track["duration_ms"]
    candidate_track = matching.TrackCandidate(
        track_ref_id=int(track["id"]),
        title=str(track["title"]),
        album_title=str(track["album_title"]) if track["album_title"] is not None else None,
        album_year=int(track["album_year"]) if track["album_year"] is not None else None,
        duration_s=(int(duration_ms) / 1000.0) if duration_ms is not None else None,
    )
    confidence = matching.confidence_for(
        candidate_track,
        video_duration_s=int(row["duration_s"]) if row["duration_s"] is not None else None,
        album_title=str(row["album"]) if row["album"] is not None else None,
        year=int(row["year"]) if row["year"] is not None else None,
    )
    now = _now()
    old_track_ref_id = int(row["track_ref_id"]) if row["track_ref_id"] is not None else None
    rule_rejected = row["error_class"] == track_rule.REASON
    with db.transaction(conn):
        conn.execute(
            "UPDATE video AS v SET track_ref_id = ?, match_confidence = ?, version_note = ?, "
            f"status = CASE WHEN {library.OBTAINED_SQL} THEN 'downloaded' "
            "WHEN v.status = 'unlinked' THEN 'discovered' ELSE v.status END, "
            "updated_at = ? WHERE v.video_id = ?",
            (track_ref_id, confidence, "relinked by user", now, video_id),
        )
        conn.execute(
            "UPDATE candidate SET track_ref_id = ?, updated_at = ? "
            "WHERE artist_id = ? AND video_id = ?",
            (track_ref_id, now, int(row["artist_id"]), video_id),
        )
        if rule_rejected:
            # The link answers the rule's objection; the video goes back to the review queue.
            conn.execute(
                "UPDATE video SET status = 'discovered', decision = NULL, error_class = NULL, "
                "error_message = NULL WHERE video_id = ? AND status = 'rejected'",
                (video_id,),
            )
            conn.execute(
                "UPDATE candidate SET status = 'pending', decided_at = NULL, decided_by = NULL "
                "WHERE artist_id = ? AND video_id = ? AND decided_by = 'auto'",
                (int(row["artist_id"]), video_id),
            )
        record_event(
            conn,
            kind="video_relinked",
            artist_id=int(row["artist_id"]),
            video_id=video_id,
            payload={
                "actor": actor,
                "old_track_ref_id": old_track_ref_id,
                "new_track_ref_id": track_ref_id,
                "confidence": confidence,
            },
        )
    if settings is not None and row["status"] in {"unlinked", "downloaded"}:
        download_engine.relink_move(settings, conn, video_id)
    return video_payload(video_row(conn, video_id))


def select_videos(
    conn: sqlite3.Connection,
    *,
    status_filter: str | None = None,
    artist_id: int | None = None,
    decision: str | None = None,
    error_class: str | None = None,
    pending_only: bool = False,
    class_filter: str | None = None,
    official_first: bool = False,
    video_id: str | None = None,
    track_ref_id: int | None = None,
    album: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[int, list[sqlite3.Row]]:
    """Filtered video rows plus the unpaginated total (shared by the API and the UI)."""
    clauses: list[str] = []
    parameters: list[object] = []
    if status_filter is not None:
        clauses.append("v.status = ?")
        parameters.append(status_filter)
    if artist_id is not None:
        clauses.append("v.artist_id = ?")
        parameters.append(artist_id)
    if decision is not None:
        clauses.append("v.decision = ?")
        parameters.append(decision)
    if error_class is not None:
        clauses.append("v.error_class = ?")
        parameters.append(error_class)
    if pending_only:
        clauses.append("v.decision IS NULL")
    if class_filter is not None:
        clauses.append("v.content_class = ?")
        parameters.append(class_filter)
    if video_id is not None:
        clauses.append("v.video_id = ?")
        parameters.append(video_id)
    if track_ref_id is not None:
        clauses.append("v.track_ref_id = ?")
        parameters.append(track_ref_id)
    if album is not None:
        # The upload's own album, or the album of the track it is linked to.
        clauses.append(
            "(v.album = ? OR EXISTS (SELECT 1 FROM track_ref x "
            "WHERE x.id = v.track_ref_id AND x.album_title = ?))"
        )
        parameters.extend((album, album))
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    order_by = (
        "ORDER BY (v.content_class = 'official_music_video') DESC, v.score DESC, v.video_id ASC"
        if official_first
        else "ORDER BY v.score DESC, v.video_id ASC"
    )
    total_row = conn.execute(f"SELECT COUNT(*) FROM video v{where}", tuple(parameters)).fetchone()
    rows = conn.execute(
        f"{_VIDEO_SELECT}{where} {order_by} LIMIT ? OFFSET ?",
        (*parameters, limit, offset),
    ).fetchall()
    return (int(total_row[0]) if total_row is not None else 0), list(rows)


def select_pending(
    conn: sqlite3.Connection,
    *,
    class_filter: str | None = None,
    artist_id: int | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[int, list[sqlite3.Row]]:
    """The review queue: the page and "Approve all" both use it, so they cannot disagree."""
    return select_videos(
        conn,
        status_filter="discovered",
        pending_only=True,
        class_filter=class_filter,
        artist_id=artist_id,
        official_first=True,
        limit=limit,
        offset=offset,
    )


_IGNORABLE_STATUSES: tuple[str, ...] = ("discovered", "failed", "skipped", "queued")
_RETRYABLE_STATUSES: tuple[str, ...] = ("failed", "ignored")


def retry_video(
    conn: sqlite3.Connection, video_id: str, *, settings: Settings, actor: str = "user"
) -> dict[str, object]:
    """Queue a failed or ignored video again as a fresh download job (operator action)."""
    row = video_row(conn, video_id)
    current = str(row["status"])
    if current not in _RETRYABLE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"only failed or ignored videos can be retried (status is {current!r})",
        )
    # Before any database write: the pool can claim the job as soon as it is queued.
    archive_removed = download_engine.remove_from_archive(settings.archive_path, video_id)
    with db.transaction(conn):
        existing = download_engine.pending_download_job(conn, video_id)
        if existing is not None:
            job_id, job_created = existing, False
            # A job waiting out its backoff is made due now, so Retry still acts at once.
            conn.execute(
                "UPDATE job SET state = 'queued', error = NULL, next_attempt_at = NULL, "
                "updated_at = ? WHERE id = ? AND state = 'failed'",
                (_now(), existing),
            )
        else:
            raw_class = row["content_class"]
            content_class = raw_class if isinstance(raw_class, str) else None
            job_id = worker.enqueue(
                conn,
                "download",
                {"video_id": video_id},
                priority=download_engine.download_job_priority(content_class),
            )
            job_created = True
        download_engine.mark_retry_state(conn, video_id)
        record_event(
            conn,
            kind="video_retried",
            artist_id=int(row["artist_id"]),
            video_id=video_id,
            payload={
                "actor": actor,
                "previous_status": current,
                "previous_error_class": (
                    str(row["error_class"]) if row["error_class"] is not None else None
                ),
                "job_id": job_id,
                "job_created": job_created,
                "archive_removed": archive_removed,
            },
        )
    return {
        "video": video_payload(video_row(conn, video_id)),
        "job_id": job_id,
        "job_created": job_created,
    }


def ignore_video(
    conn: sqlite3.Connection, video_id: str, *, actor: str = "user"
) -> dict[str, object]:
    """Ignore a video: it leaves every sweep until it is unignored (operator action)."""
    row = video_row(conn, video_id)
    current = str(row["status"])
    if current == "ignored":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="video is already ignored"
        )
    if current == "downloading":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="video is downloading; cancel its job first",
        )
    if library.is_obtained({"status": row["status"], "path": row["path"]}):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="video is already obtained"
        )
    if current not in _IGNORABLE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"cannot ignore a video with status {current!r}",
        )
    now = _now()
    with db.transaction(conn):
        conn.execute(
            "UPDATE video SET status = 'ignored', ignored_at = ?, updated_at = ? "
            "WHERE video_id = ?",
            (now, now, video_id),
        )
        cancelled = download_engine.cancel_refused_download_jobs(
            conn, video_id, error="ignored by operator"
        )
        record_event(
            conn,
            kind="video_ignored",
            artist_id=int(row["artist_id"]),
            video_id=video_id,
            payload={
                "actor": actor,
                "previous_status": current,
                "error_class": str(row["error_class"]) if row["error_class"] is not None else None,
                "cancelled_jobs": int(cancelled),
            },
        )
    return video_payload(video_row(conn, video_id))


def unignore_video(
    conn: sqlite3.Connection, video_id: str, *, actor: str = "user"
) -> dict[str, object]:
    """Return an ignored video to the library as ``discovered``."""
    row = video_row(conn, video_id)
    current = str(row["status"])
    if current != "ignored":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"only ignored videos can be unignored (status is {current!r})",
        )
    with db.transaction(conn):
        conn.execute(
            "UPDATE video SET status = 'discovered', ignored_at = NULL, updated_at = ? "
            "WHERE video_id = ?",
            (_now(), video_id),
        )
        record_event(
            conn,
            kind="video_unignored",
            artist_id=int(row["artist_id"]),
            video_id=video_id,
            payload={
                "actor": actor,
                "previous_status": "ignored",
                "error_class": str(row["error_class"]) if row["error_class"] is not None else None,
            },
        )
    return video_payload(video_row(conn, video_id))


NOT_DOWNLOADED = "not_downloaded"
DELETE_REFUSALS: dict[str, str] = {
    NOT_DOWNLOADED: "it has no downloaded file",
    "outside_share": "its file is not in the music-videos share",
    "not_a_vibarr_video": "its path is not a regular .mp4 file",
    "share_unavailable": "the folder of its file is missing; check that the share is mounted",
    "path_shared": "another video uses the same file",
}


def _delete_refused(reason: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail=f"not deleted ({reason}): {DELETE_REFUSALS[reason]}",
    )


def owner_deleted(row: sqlite3.Row) -> bool:
    """True when the owner deleted this video and has not approved it since."""
    return bool(row["status"] == "rejected" and row["error_class"] == track_rule.OWNER_REASON)


def _check_deletable(row: sqlite3.Row) -> None:
    if not library.is_obtained({"status": row["status"], "path": row["path"]}):
        raise _delete_refused(NOT_DOWNLOADED)


def plan_delete(
    settings: Settings, conn: sqlite3.Connection, row: sqlite3.Row
) -> track_rule.Deletion:
    """What :func:`delete_video` would remove.  Writes nothing; raises the same refusals."""
    if owner_deleted(row):
        return track_rule.Deletion()
    _check_deletable(row)
    plan = track_rule.plan_deletion(settings, conn, row)
    if plan.keep_reason is not None:
        raise _delete_refused(plan.keep_reason)
    return plan


def _deletion_payload(
    row: sqlite3.Row, deletion: track_rule.Deletion, *, already: bool
) -> dict[str, object]:
    return {
        "video_id": str(row["video_id"]),
        "artist_id": int(row["artist_id"]),
        "artist": str(row["artist_name"]),
        "title": str(row["title"]),
        "already_deleted": already,
        "deleted_files": [item.as_dict() for item in deletion.files],
        "bytes_freed": deletion.bytes_freed,
    }


def delete_video(
    settings: Settings, conn: sqlite3.Connection, video_id: str, *, actor: str = "user"
) -> dict[str, object]:
    """Delete one placed video and its sidecars; only an approval brings it back.

    Repeating the call changes nothing, or finishes a deletion that failed part-way.
    """
    row = video_row(conn, video_id)
    if owner_deleted(row):
        return _deletion_payload(row, track_rule.Deletion(), already=True)
    _check_deletable(row)
    try:
        deletion = track_rule.delete_for_owner(settings, conn, row, actor=actor)
    except (OSError, sqlite3.Error) as exc:
        logger.exception(
            "deletion interrupted", extra={"event": "video_delete_failed", "video_id": video_id}
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="the deletion was interrupted and is not recorded. "
            "Repeat the call to finish it.",
        ) from exc
    if deletion.keep_reason is not None:
        raise _delete_refused(deletion.keep_reason)
    if deletion.failed is not None:
        gone = ", ".join(item.file for item in deletion.files) or "nothing"
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"could not remove {deletion.failed}; the video is not recorded as deleted. "
            f"Removed before that: {gone}. Repeat the call to finish it.",
        )
    plex_refresh.request_after_deletion(settings, conn, int(row["artist_id"]))
    return _deletion_payload(row, deletion, already=False)


def find_videos(
    conn: sqlite3.Connection,
    *,
    status_filter: str | None = None,
    artist_id: int | None = None,
    decision: str | None = None,
    pending: bool = False,
    content_class: str | None = None,
    error_class: str | None = None,
    album: str | None = None,
    track_ref_id: int | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[int, list[sqlite3.Row]]:
    """The filters of ``GET /api/videos`` and the MCP tool.  Unknown values are refused."""
    if status_filter is not None and status_filter not in VIDEO_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"unknown status {status_filter!r}",
        )
    if decision is not None and decision not in {"auto", "approved", "rejected"}:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"unknown decision {decision!r}",
        )
    if content_class is not None and content_class not in content.CLASSES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"unknown content class {content_class!r}",
        )
    if pending and (decision is not None or status_filter not in {None, "discovered"}):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="pending cannot be combined with that status or decision",
        )
    return select_videos(
        conn,
        # The review queue, exactly as :func:`select_pending` reads it.
        status_filter="discovered" if pending else status_filter,
        pending_only=pending,
        official_first=pending,
        artist_id=artist_id,
        decision=decision,
        class_filter=content_class,
        error_class=error_class,
        album=album,
        track_ref_id=track_ref_id,
        limit=limit,
        offset=offset,
    )


@router.get("/videos")
def list_videos(
    request: Request,
    status_filter: str | None = Query(default=None, alias="status"),
    artist_id: int | None = None,
    decision: str | None = None,
    pending: bool = False,
    content_class: str | None = None,
    error_class: str | None = None,
    album: str | None = None,
    track_ref_id: int | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    """Videos with score, signals, thumbnail, track match and candidate provenance."""
    total, rows = find_videos(
        get_db(request),
        status_filter=status_filter,
        artist_id=artist_id,
        decision=decision,
        pending=pending,
        content_class=content_class,
        error_class=error_class,
        album=album,
        track_ref_id=track_ref_id,
        limit=limit,
        offset=offset,
    )
    return {"total": total, "videos": [video_payload(row) for row in rows]}


@router.get("/videos/{video_id}")
def get_video(request: Request, video_id: str) -> dict[str, object]:
    """One video with its full explanation."""
    return video_payload(video_row(get_db(request), video_id))


def _dry_run(plan: BulkApprovalPlan) -> dict[str, object]:
    return {
        "dry_run": True,
        "matched": plan.matched,
        "ready": len(plan.ready),
        "skipped": [item.as_dict() for item in plan.skipped],
        "confirm": plan.token,
    }


@router.post("/videos/approve-all")
def post_approve_all(request: Request, body: ApproveAllRequest) -> dict[str, object]:
    """Approve the whole review filter: without ``confirm`` only a dry run."""
    conn = get_db(request)
    settings = get_settings(request)
    check_bulk_filter(conn, body.content_class, body.artist_id)
    if body.confirm is not None:
        result = approve_pending(
            settings,
            conn,
            token=body.confirm,
            class_filter=body.content_class,
            artist_id=body.artist_id,
            actor="user",
        )
        if result is not None:
            return {
                "dry_run": False,
                "approved": result.approved,
                "skipped": [item.as_dict() for item in result.skipped],
            }
    plan = plan_bulk_approval(
        settings, conn, class_filter=body.content_class, artist_id=body.artist_id
    )
    if body.confirm is None:
        return _dry_run(plan)
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            **_dry_run(plan),
            "message": "The set of videos changed. Nothing was approved.",
        },
    )


@router.post("/videos/{video_id}/approve")
def post_approve(request: Request, video_id: str) -> dict[str, object]:
    """Approve a candidate — the human decision the review queue records."""
    return approve_video(get_db(request), video_id, actor="user")


@router.post("/videos/{video_id}/reject")
def post_reject(request: Request, video_id: str) -> dict[str, object]:
    """Reject a candidate; the row stays visible with its score."""
    return reject_video(get_db(request), video_id, actor="user")


@router.post("/videos/{video_id}/relink")
def post_relink(request: Request, video_id: str, body: RelinkRequest) -> dict[str, object]:
    """Link a video to a track of the same artist; moves an already-placed file inline."""
    return relink_video(
        get_db(request),
        video_id,
        body.track_ref_id,
        actor="user",
        settings=get_settings(request),
    )


@router.post("/videos/{video_id}/retry")
def post_retry(request: Request, video_id: str) -> dict[str, object]:
    """Retry a failed or ignored video: a fresh download job and cleared failure fields."""
    return retry_video(get_db(request), video_id, settings=get_settings(request), actor="user")


@router.post("/videos/{video_id}/ignore")
def post_ignore(request: Request, video_id: str) -> dict[str, object]:
    """Ignore a video so no sweep or re-discovery picks it up again."""
    return ignore_video(get_db(request), video_id, actor="user")


@router.post("/videos/{video_id}/unignore")
def post_unignore(request: Request, video_id: str) -> dict[str, object]:
    """Return an ignored video to discovered."""
    return unignore_video(get_db(request), video_id, actor="user")


@router.post("/videos/{video_id}/delete")
def post_delete(request: Request, video_id: str) -> dict[str, object]:
    """Delete a placed video and its sidecars; it is never fetched again unless approved."""
    return delete_video(get_settings(request), get_db(request), video_id, actor="user")
