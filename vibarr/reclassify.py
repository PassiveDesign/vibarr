"""Post-download content reclassification and the ``classify-content`` backfill (VIBARR-8).

Every download already writes ``<stem>.info.json`` and ``<stem>.description`` beside the
placed file.  This module reads those sidecars (the real upload ``title``, ``description``,
``tags`` and ``live_status`` — with ``was_live: true`` mapped to ``was_live``), classifies
the placed video, and persists the class, its source (``info_json``/``description``) and the
evidence on the ``video`` row.  It never touches ``decision``, ``status``, ``content_type``,
``path`` or any file: nothing is deleted or moved.

The same sidecar reader powers :func:`backfill` (the ``classify-content`` maintenance
command): a title/probe pass over every row that re-applies the hold policy to ``auto`` and
pending rows (holding an auto row whose class is not ``official_music_video`` and cancelling
its ``queued`` download job), followed by a pass over placed videos reading their sidecars.
Both passes are idempotent; the module never imports :mod:`vibarr.download` at import time
(``download`` imports this module), it lazily imports the cancel helper inside :func:`backfill`.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast, get_args

from vibarr import content, storage
from vibarr.adapters.base import as_bool, as_str
from vibarr.adapters.oembed import TitleProber
from vibarr.models import ContentType

logger = logging.getLogger("vibarr.reclassify")

_CONTENT_TYPES: tuple[str, ...] = tuple(str(value) for value in get_args(ContentType))


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _content_type(raw: object) -> ContentType:
    value = str(raw or "music_video")
    return cast(ContentType, value) if value in _CONTENT_TYPES else "music_video"


def read_placed_sidecars(target: Path) -> tuple[dict[str, object] | None, str | None]:
    """Read the placed ``<stem>.info.json`` and ``<stem>.description`` sidecars, best effort.

    Any ``OSError``, invalid JSON or non-object JSON counts as that sidecar being absent;
    this function never raises for a sidecar problem.
    """
    info: dict[str, object] | None = None
    info_path = target.with_name(f"{target.stem}.info.json")
    try:
        raw = json.loads(info_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = None
    if isinstance(raw, dict):
        info = cast("dict[str, object]", raw)
    description_text: str | None = None
    description_path = target.with_name(f"{target.stem}.description")
    try:
        description_text = description_path.read_text(encoding="utf-8")
    except OSError:
        description_text = None
    return info, description_text


def classify_placed(
    title: str,
    info: Mapping[str, object] | None,
    description_text: str | None,
) -> content.Classification | None:
    """Classify a placed video from its sidecars; ``None`` when both are absent.

    The sidecar ``title`` (the upload's real title) wins over the stored row title; a
    description from ``info.json`` wins over the plain-text ``.description`` file;
    ``was_live: true`` with no ``live_status`` (or ``not_live``) becomes ``was_live``.
    """
    if info is None and description_text is None:
        return None
    source: content.ContentSource = "info_json" if info is not None else "description"
    info_map: Mapping[str, object] = info if info is not None else {}
    classify_title = as_str(info_map.get("title")) or title
    description = as_str(info_map.get("description")) or description_text
    raw_tags = info_map.get("tags")
    if isinstance(raw_tags, list):
        tags: tuple[str, ...] = tuple(tag for tag in raw_tags if isinstance(tag, str))
    else:
        tags = ()
    live_status = as_str(info_map.get("live_status"))
    if as_bool(info_map.get("was_live")) and live_status in (None, "", "not_live"):
        live_status = "was_live"
    return content.classify(classify_title, description, tags, live_status, source=source)


def sidecar_classification(title: str, target: Path) -> content.Classification | None:
    """Read ``target``'s sidecars and classify it; ``None`` when neither sidecar exists."""
    info, description_text = read_placed_sidecars(target)
    return classify_placed(title, info, description_text)


def record_placement_classification(
    conn: sqlite3.Connection, video_id: str, title: str, target: Path
) -> str | None:
    """Classify one just-placed video from its sidecars and record the result + event.

    Only the content columns and ``updated_at`` are written (and only when they changed);
    ``decision``, ``status``, ``content_type``, ``path`` and every file are untouched.
    Returns the classified class, or ``None`` when no readable sidecar exists.
    """
    cls = sidecar_classification(title, target)
    if cls is None:
        return None
    row = conn.execute(
        "SELECT artist_id, content_class, content_class_source, content_class_evidence "
        "FROM video WHERE video_id = ?",
        (video_id,),
    ).fetchone()
    if row is None:
        return None
    previous = str(row["content_class"]) if row["content_class"] is not None else None
    stored_source = (
        str(row["content_class_source"]) if row["content_class_source"] is not None else None
    )
    stored_evidence = (
        str(row["content_class_evidence"]) if row["content_class_evidence"] is not None else None
    )
    evidence = cls.evidence_json()
    if previous != cls.content_class or stored_source != cls.source or stored_evidence != evidence:
        conn.execute(
            "UPDATE video SET content_class = ?, content_class_source = ?, "
            "content_class_evidence = ?, updated_at = ? WHERE video_id = ?",
            (cls.content_class, cls.source, evidence, _now(), video_id),
        )
    mismatch = previous is not None and previous != cls.content_class
    kind = "content_mismatch" if mismatch else "content_classified"
    storage.record_event(
        conn,
        kind=kind,
        artist_id=int(row["artist_id"]),
        video_id=video_id,
        payload={
            "content_class": cls.content_class,
            "previous_class": previous,
            "source": cls.source,
            "evidence": cast("object", json.loads(evidence)),
            "path": str(target),
        },
    )
    logger.info(
        "content classified from sidecar",
        extra={
            "event": kind,
            "video_id": video_id,
            "content_class": cls.content_class,
            "previous_class": previous,
            "source": cls.source,
        },
    )
    return cls.content_class


@dataclass(frozen=True, slots=True)
class ContentBackfillReport:
    """Counts for one ``classify-content`` run; ``as_dict()`` is the CLI's JSON line."""

    scanned: int = 0
    updated: int = 0
    unchanged: int = 0
    probed: int = 0
    probe_failed: int = 0
    held: int = 0
    jobs_cancelled: int = 0
    placed_checked: int = 0
    placed_updated: int = 0
    placed_missing: int = 0

    def as_dict(self) -> dict[str, int]:
        """JSON-ready summary, field order fixed."""
        return {
            "scanned": self.scanned,
            "updated": self.updated,
            "unchanged": self.unchanged,
            "probed": self.probed,
            "probe_failed": self.probe_failed,
            "held": self.held,
            "jobs_cancelled": self.jobs_cancelled,
            "placed_checked": self.placed_checked,
            "placed_updated": self.placed_updated,
            "placed_missing": self.placed_missing,
        }


def _probe_targets(conn: sqlite3.Connection, limit: int) -> set[str]:
    """Unprobed auto/review rows (auto first, then score) — at most ``limit``."""
    rows = conn.execute(
        "SELECT video_id FROM video WHERE probed_at IS NULL "
        "AND status IN ('discovered', 'queued') "
        "AND (decision = 'auto' OR decision IS NULL) "
        "ORDER BY (decision = 'auto') DESC, score DESC, video_id ASC LIMIT ?",
        (limit,),
    ).fetchall()
    return {str(row["video_id"]) for row in rows}


def backfill(
    conn: sqlite3.Connection,
    *,
    probe: bool = False,
    limit: int = 0,
    prober: TitleProber | None = None,
) -> ContentBackfillReport:
    """Classify every stored video, optionally probe titles, hold auto rows, walk sidecars."""
    from vibarr import download as download_engine

    targets: set[str] = set()
    if probe and prober is not None and limit > 0:
        targets = _probe_targets(conn, limit)

    scanned = updated = unchanged = probed = probe_failed = held = 0
    held_ids: list[str] = []
    rows = conn.execute(
        "SELECT v.video_id, v.title, v.score, v.status, v.decision, v.content_class, "
        "v.content_class_source, v.content_class_evidence, v.content_type, v.probed_title, "
        "v.probed_at, a.content_types AS artist_content_types "
        "FROM video v JOIN artist a ON a.id = v.artist_id ORDER BY v.video_id"
    ).fetchall()

    for row in rows:
        scanned += 1
        video_id = str(row["video_id"])
        title = str(row["title"])
        stored_title = str(row["probed_title"]) if row["probed_title"] is not None else None
        stored_at = str(row["probed_at"]) if row["probed_at"] is not None else None
        new_probed_title: str | None = None
        new_probed_at: str | None = stored_at
        if video_id in targets and stored_at is None and prober is not None:
            fetched = prober.probe_title(video_id)
            new_probed_at = _now()
            if fetched is not None:
                new_probed_title = fetched
                probed += 1
            else:
                probe_failed += 1
        effective = new_probed_title or stored_title
        if effective is not None:
            classification = content.classify(effective, source="probe")
        else:
            classification = content.classify(title, source="title")
        evidence = classification.evidence_json()
        stored_source = (
            str(row["content_class_source"]) if row["content_class_source"] is not None else None
        )
        stored_class = str(row["content_class"]) if row["content_class"] is not None else None
        stored_evidence = (
            str(row["content_class_evidence"])
            if row["content_class_evidence"] is not None
            else None
        )
        writable = stored_source is None or stored_source in {"title", "probe"}
        if writable:
            probed_title_after = new_probed_title if new_probed_title is not None else stored_title
            if (
                stored_class != classification.content_class
                or stored_source != classification.source
                or stored_evidence != evidence
                or stored_title != probed_title_after
                or stored_at != new_probed_at
            ):
                conn.execute(
                    "UPDATE video SET content_class = ?, content_class_source = ?, "
                    "content_class_evidence = ?, probed_title = ?, probed_at = ?, "
                    "updated_at = ? WHERE video_id = ?",
                    (
                        classification.content_class,
                        classification.source,
                        evidence,
                        probed_title_after,
                        new_probed_at,
                        _now(),
                        video_id,
                    ),
                )
                updated += 1
            else:
                unchanged += 1
        else:
            unchanged += 1

        decision = str(row["decision"]) if row["decision"] is not None else None
        if decision in {None, "auto"}:
            artist_types = (
                str(row["artist_content_types"])
                if row["artist_content_types"] is not None
                else None
            )
            current_type = _content_type(row["content_type"])
            outcome = content.apply_policy(
                band="auto" if decision == "auto" else "pending",
                content_class=classification.content_class,
                content_types_json=artist_types,
                current_content_type=current_type,
            )
            if outcome.content_type != current_type:
                conn.execute(
                    "UPDATE video SET content_type = ?, updated_at = ? WHERE video_id = ?",
                    (outcome.content_type, _now(), video_id),
                )
            if (
                decision == "auto"
                and outcome.held
                and str(row["status"]) in {"discovered", "queued"}
            ):
                conn.execute(
                    "UPDATE video SET decision = NULL, "
                    "status = CASE WHEN status = 'queued' THEN 'discovered' ELSE status END, "
                    "content_class = ?, content_class_source = ?, content_class_evidence = ?, "
                    "updated_at = ? WHERE video_id = ? "
                    "AND decision = 'auto' AND status IN ('discovered', 'queued')",
                    (
                        classification.content_class,
                        classification.source,
                        evidence,
                        _now(),
                        video_id,
                    ),
                )
                held += 1
                held_ids.append(video_id)

    jobs_cancelled = download_engine.cancel_queued_download_jobs(conn, held_ids) if held_ids else 0

    placed_checked = placed_updated = placed_missing = 0
    placed_rows = conn.execute(
        "SELECT video_id, title, path, content_class, content_class_source, "
        "content_class_evidence FROM video WHERE status IN ('downloaded', 'unlinked') "
        "AND path IS NOT NULL AND path <> '' ORDER BY video_id"
    ).fetchall()
    for placed_row in placed_rows:
        placed_checked += 1
        cls = sidecar_classification(str(placed_row["title"]), Path(str(placed_row["path"])))
        if cls is None:
            placed_missing += 1
            continue
        evidence = cls.evidence_json()
        stored_class = (
            str(placed_row["content_class"]) if placed_row["content_class"] is not None else None
        )
        stored_source = (
            str(placed_row["content_class_source"])
            if placed_row["content_class_source"] is not None
            else None
        )
        stored_evidence = (
            str(placed_row["content_class_evidence"])
            if placed_row["content_class_evidence"] is not None
            else None
        )
        if (
            stored_class == cls.content_class
            and stored_source == cls.source
            and stored_evidence == evidence
        ):
            continue
        conn.execute(
            "UPDATE video SET content_class = ?, content_class_source = ?, "
            "content_class_evidence = ?, updated_at = ? WHERE video_id = ?",
            (cls.content_class, cls.source, evidence, _now(), str(placed_row["video_id"])),
        )
        if stored_class != cls.content_class:
            placed_updated += 1

    conn.commit()
    report = ContentBackfillReport(
        scanned=scanned,
        updated=updated,
        unchanged=unchanged,
        probed=probed,
        probe_failed=probe_failed,
        held=held,
        jobs_cancelled=jobs_cancelled,
        placed_checked=placed_checked,
        placed_updated=placed_updated,
        placed_missing=placed_missing,
    )
    logger.info(
        "content backfill finished",
        extra={"event": "content_backfill", **report.as_dict()},
    )
    return report
