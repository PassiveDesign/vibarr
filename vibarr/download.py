"""The download engine: exact argv, failure classes, staging, placement, idempotency.

One download is one ``download`` job whose payload is ``{"video_id": ...}``; the job row
carries the retry state, so a restart resumes from the queue instead of from scratch.  The
engine itself is deliberately linear and auditable:

1. **Idempotency first** — a row whose recorded path exists is skipped; a staged file (or a
   yt-dlp archive hit) short-circuits the network.
2. **Download into staging** — ``<musicvideos>/.staging/<video_id>/<video_id>.%(ext)s``, never
   directly into the library, so a crash can only leave a resumable ``.part`` behind.
3. **Faststart proof** — :mod:`vibarr.faststart` parses the top-level boxes; when ``moov`` is
   not first, a lossless ``ffmpeg -c copy -movflags +faststart`` remux runs before placement
   (the merge path alone does not cover the single-format ``b[ext=mp4]`` fallback).
4. **Plex-legal placement** — :mod:`vibarr.naming` builds the filename, :mod:`vibarr.storage`
   places it through ``.part`` + ``os.replace``, and every placement writes a ``file_placed``
   event carrying the naming inputs so "why is this file named this?" is answerable from the
   audit log alone.
5. **Sidecars** — ``.nfo``, ``.info.json``, ``.description`` and the artwork
   (:mod:`vibarr.nfo`) for the NFO profile that applies to the target (``kodi`` by default,
   ``plex`` for files under the music-videos share when ``VIBARR_NFO_PROFILE=plex``, or the
   ``plex-series`` TV layout — ``Season 01/<Artist> - S01E01 - <Song>.mp4`` with
   ``tvshow.nfo``, ``<episodedetails>`` NFOs and show/episode artwork — when the setting is
   ``plex-series``), plus embedded tags when mutagen can write them.

Failures are classified from yt-dlp's output tail into the plan's six classes
(``geo_blocked``, ``members_only``, ``removed``, ``age_gated``, ``bot_check``, ``no_stream``).
``bot_check`` is the one class that retries — but only once, and only in ``auto`` mode, with a
different ``player_client``; see :data:`FALLBACK_PLAYER_CLIENT`.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Literal, Protocol, cast
from zoneinfo import ZoneInfo

from vibarr import (
    db,
    faststart,
    naming,
    nfo,
    reclassify,
    series,
    storage,
    track_rule,
    worker,
)
from vibarr.adapters.base import HttpJsonTransport
from vibarr.adapters.imvdb import ImvdbAdapter, ImvdbVideo, entity_id_map
from vibarr.adapters.ytdlp import (
    DOWNLOAD_TIMEOUT_S,
    ProcessOutcome,
    Runner,
    YtDlpAdapter,
    cookies_session_copy,
)
from vibarr.config import AUTO_PLAYER_CLIENT, MAX_CONCURRENCY, NfoProfile, Settings
from vibarr.log import current_job_id, job_context
from vibarr.models import ContentType

logger = logging.getLogger("vibarr.download")


class DirectorSource(Protocol):
    """The one IMVDb capability the download path needs (injected in tests)."""

    def artist_videos(self, entity_id: int) -> Sequence[ImvdbVideo]:
        """The entity's videos, each carrying its primary YouTube id and director."""
        ...


FailureClass = Literal[
    "geo_blocked",
    "members_only",
    "removed",
    "age_gated",
    "bot_check",
    "no_stream",
    "target_conflict",
]

FAILURE_CLASSES: Final[tuple[str, ...]] = (
    "geo_blocked",
    "members_only",
    "removed",
    "age_gated",
    "bot_check",
    "no_stream",
    "target_conflict",
)

#: Merge container and the documented MP4 mux position for the faststart flag (findings §1).
MERGE_OUTPUT_FORMAT: Final[str] = "mp4"
POSTPROCESSOR_ARGS: Final[str] = "Merger+ffmpeg_o:-movflags +faststart"

#: Player-client policy.  ``VIBARR_YTDLP_PLAYER_CLIENT=auto`` (the default) sends the plain M3
#: argv first and, only when yt-dlp's own output classifies as ``bot_check``, retries once with
#: the embedded client — which answered without cookies on a live egress and still exposed
#: avc1 up to 1080p plus mp4a.  An explicit value is passed straight to ``--extractor-args``
#: and is never overridden by a fallback.
FALLBACK_PLAYER_CLIENT: Final[str] = "tv_embedded"
EXTRACTOR_ARGS_FLAG: Final[str] = "--extractor-args"
#: bgutil HTTP PO-token provider namespace registered by the bundled yt-dlp plugin.  Every
#: invocation carries exactly one of ``base_url=<url>`` (operator configured) or
#: ``disable=true`` (off), so the plugin never probes 127.0.0.1:4416 on its own default.
POT_EXTRACTOR_KEY: Final[str] = "youtubepot-bgutilhttp"

#: Failure classification patterns, matched against the tail of a failed run (plan §M3.3).
FAILURE_PATTERNS: Final[tuple[tuple[FailureClass, re.Pattern[str]], ...]] = (
    (
        "bot_check",
        re.compile(
            r"confirm you(?:'|’)?re not a bot|sign in to confirm you(?:'|’)?re not a bot|"
            r"your browser(?:'|’)?s? (?:is )?not supported|"
            r"please sign in|cookies are no longer valid",
            re.IGNORECASE,
        ),
    ),
    (
        "age_gated",
        re.compile(
            r"confirm your age|age[- ]restricted|inappropriate for some users|"
            r"sign in to confirm your age",
            re.IGNORECASE,
        ),
    ),
    (
        "members_only",
        re.compile(
            r"join this channel|members[- ]only|available to this channel(?:'|’)?s members",
            re.IGNORECASE,
        ),
    ),
    (
        "geo_blocked",
        re.compile(
            r"not available in your country|not available in your location|"
            r"blocked it in your country|geo[- ]?restricted|"
            r"uploader has not made this video available",
            re.IGNORECASE,
        ),
    ),
    (
        "removed",
        re.compile(
            r"video unavailable|has been removed|no longer available|"
            r"account associated with this video has been terminated|"
            r"this video is private|this video has been deleted",
            re.IGNORECASE,
        ),
    ),
    (
        "no_stream",
        re.compile(
            r"requested format is not available|no video formats found|"
            r"unable to extract|no suitable format|unable to download webpage",
            re.IGNORECASE,
        ),
    ),
)

#: Presented to the operator when a download still answers with a bot check after the fallback
#: client was tried (or when an explicit client was pinned).  Never names a path.
BOT_CHECK_HELP: Final[str] = (
    "YouTube answered with a bot check: set VIBARR_POT_PROVIDER_URL to a bgutil PO-token "
    "provider, mount a valid cookies.txt (read-only) and set VIBARR_COOKIES_FILE, or set "
    "VIBARR_YTDLP_PLAYER_CLIENT to a player client that answers from this network, then retry "
    "the job"
)

#: Stored on a video whose id is in the archive while no file exists for it.
ARCHIVE_HIT_HELP: Final[str] = (
    "the download archive already lists this video but Vibarr has no file for it; "
    "Retry removes the archive entry and downloads it again"
)

ARCHIVE_SKIP_MARKER: Final[str] = "has already been recorded in the archive"
_ERROR_EXCERPT_CHARS: Final[int] = 500


class DownloadError(RuntimeError):
    """A download failed; ``error_class`` is one of :data:`FAILURE_CLASSES` or ``None``."""

    def __init__(self, error_class: FailureClass | None, message: str) -> None:
        super().__init__(message)
        self.error_class = error_class

    @property
    def retryable(self) -> bool:
        """``bot_check`` and ``target_conflict`` surface immediately; the rest may retry."""
        return self.error_class not in {"bot_check", "target_conflict"}


@dataclass(frozen=True, slots=True)
class VideoRecord:
    """One ``video`` row joined with its artist and linked track."""

    video_id: str
    artist_id: int
    artist_name: str
    artist_mbid: str | None
    title: str
    song_title: str | None
    album: str | None
    year: int | None
    content_type: ContentType
    duration_s: int | None
    channel_id: str | None
    uploader: str | None
    description: str | None
    status: str
    path: str | None
    track_ref_id: int | None
    track_title: str | None
    track_filename: str | None
    track_path: str | None
    track_album: str | None
    track_year: int | None
    track_number: int | None
    published_at: str | None = None
    downloaded_at: str | None = None
    quality: str | None = None
    episode_number: int | None = None
    content_class: str | None = None

    @property
    def song(self) -> str:
        """The song title written into filenames and tags (never the raw upload title)."""
        return self.song_title or self.track_title or self.title


@dataclass(frozen=True, slots=True)
class DownloadOutcome:
    """What one download job produced."""

    video_id: str
    outcome: Literal["new", "changed", "already", "archived", "failed", "cancelled"]
    path: Path | None = None
    error_class: FailureClass | None = None
    size_bytes: int | None = None
    quality: str | None = None
    yt_dlp_version: str | None = None
    message: str = ""


@dataclass(frozen=True, slots=True)
class SweepReport:
    """Counts for one sweep run; ``line()`` is the acceptance-criteria report line."""

    new: int = 0
    changed: int = 0
    already: int = 0
    archived: int = 0
    failed: Counter[str] = field(default_factory=Counter)
    failed_artists: dict[int, str] = field(default_factory=dict)
    paused: bool = False
    quiet_hours: bool = False
    rate_limited: bool = False
    queued: int = 0

    def line(self) -> str:
        """``"0 new, 0 changed"`` — the second-run proof."""
        return f"{self.new} new, {self.changed} changed"

    def as_dict(self) -> dict[str, object]:
        """JSON-ready summary for the CLI and the job log."""
        return {
            "new": self.new,
            "changed": self.changed,
            "already": self.already,
            "archived": self.archived,
            "failed": dict(self.failed),
            "failed_artists": {str(key): value for key, value in self.failed_artists.items()},
            "paused": self.paused,
            "quiet_hours": self.quiet_hours,
            "rate_limited": self.rate_limited,
            "queued": self.queued,
        }


def _job_id() -> int | None:
    """The numeric ``job_id`` bound to this context, or ``None`` outside a job."""
    raw = current_job_id()
    return int(raw) if raw.isdigit() else None


def _now(clock: Callable[[], datetime] | None = None) -> datetime:
    return datetime.now(UTC) if clock is None else clock()


def now_iso(clock: Callable[[], datetime] | None = None) -> str:
    """Current UTC time in the schema's ISO-8601 form."""
    return _now(clock).strftime("%Y-%m-%dT%H:%M:%SZ")


def _content_type(raw: object) -> ContentType:
    value = str(raw or "music_video")
    return cast(ContentType, value) if value in naming.content_types() else "music_video"


def _excerpt(text: str) -> str:
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    return " | ".join(lines[-3:])[:_ERROR_EXCERPT_CHARS]


def classify_failure(text: str) -> FailureClass | None:
    """Map a failed run's output tail onto one of the six failure classes."""
    for error_class, pattern in FAILURE_PATTERNS:
        if pattern.search(text):
            return error_class
    return None


def archive_contains(archive_path: Path, video_id: str) -> bool:
    """True when yt-dlp's download archive already lists ``video_id``."""
    try:
        with archive_path.open(encoding="utf-8", errors="replace") as handle:
            return any(line.strip().endswith(video_id) for line in handle)
    except OSError:
        return False


def remove_from_archive(archive_path: Path, video_id: str) -> bool:
    """Drop ``video_id`` from yt-dlp's download archive; True when an entry was removed.

    The file is edited in place under the same ``flock`` yt-dlp takes to append, so an entry
    written by a running download is never lost.  Matching mirrors :func:`archive_contains`.
    """
    if not video_id:
        return False
    try:
        handle = archive_path.open("r+b")
    except FileNotFoundError:
        return False
    suffix = video_id.encode("utf-8")
    with handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        lines = handle.readlines()
        kept = [line for line in lines if not line.strip().endswith(suffix)]
        if len(kept) == len(lines):
            return False
        handle.seek(0)
        handle.writelines(kept)
        handle.truncate()
        handle.flush()
        os.fsync(handle.fileno())
    return True


def pot_provider_extractor_arg(settings: Settings) -> str:
    """The ``youtubepot-bgutilhttp`` extractor arg for one yt-dlp invocation."""
    if settings.pot_provider_url:
        return f"{POT_EXTRACTOR_KEY}:base_url={settings.pot_provider_url}"
    return f"{POT_EXTRACTOR_KEY}:disable=true"


def format_selector(max_height: int) -> str:
    """The brief's format ladder: AVC video up to ``max_height`` + AAC audio, mp4 fallback."""
    return f"bv*[vcodec^=avc1][height<={max_height}]+ba[acodec^=mp4a]/b[ext=mp4]"


def build_download_argv(
    settings: Settings,
    video_id: str,
    *,
    cookies: Path | None = None,
    player_client: str | None = None,
) -> tuple[str, ...]:
    """The exact yt-dlp argv for one download (asserted in ``test_download.py``).

    The ``player_client`` comes from ``VIBARR_YTDLP_PLAYER_CLIENT`` unless one is passed
    explicitly (the bot-check fallback passes :data:`FALLBACK_PLAYER_CLIENT`).  ``auto``
    means "leave the client to yt-dlp", so it never adds a ``youtube:player_client`` flag.
    The PO-token arg is always present: ``youtubepot-bgutilhttp:base_url=<url>`` when
    ``VIBARR_POT_PROVIDER_URL`` is set, ``youtubepot-bgutilhttp:disable=true`` when unset, so
    the bundled plugin never probes its loopback default.  The bot-check fallback inherits it
    because ``_run_download()`` re-calls this function.
    """
    binary = settings.ytdlp_resolved or Path(settings.ytdlp_bin)
    staging = settings.staging_dir / video_id
    client = settings.ytdlp_player_client if player_client is None else player_client
    argv = [
        str(binary),
        "--format",
        format_selector(settings.max_height),
        "--merge-output-format",
        MERGE_OUTPUT_FORMAT,
        "--postprocessor-args",
        POSTPROCESSOR_ARGS,
        "--write-info-json",
        "--write-description",
        "--write-thumbnail",
        "--convert-thumbnails",
        "jpg",
        "--embed-thumbnail",
        "--no-playlist",
        "--no-progress",
        "--newline",
        "--download-archive",
        str(settings.archive_path),
        "--output",
        str(staging / f"{video_id}.%(ext)s"),
    ]
    if client != AUTO_PLAYER_CLIENT:
        argv.extend([EXTRACTOR_ARGS_FLAG, f"youtube:player_client={client}"])
    argv.extend([EXTRACTOR_ARGS_FLAG, pot_provider_extractor_arg(settings)])
    if cookies is not None:
        argv.extend(["--cookies", str(cookies)])
    argv.append(f"https://www.youtube.com/watch?v={video_id}")
    return tuple(argv)


#: The columns every :class:`VideoRecord` query selects (shared by :func:`load_video`,
#: :func:`downloadable_videos` and :func:`obtained_videos`).
_VIDEO_RECORD_COLUMNS: Final[str] = (
    "v.video_id, v.artist_id, v.title, v.song_title, v.album, v.year, "
    "v.content_type, v.duration_s, v.channel_id, v.uploader, v.description, v.status, "
    "v.path, v.episode_number, v.track_ref_id, v.published_at, v.downloaded_at, v.quality, "
    "v.content_class, "
    "a.name AS artist_name, a.mbid AS artist_mbid, "
    "t.title AS track_title, t.filename AS track_filename, t.path AS track_path, "
    "t.album_title AS track_album, t.album_year AS track_year, "
    "t.absolute_track_number AS track_number"
)
_VIDEO_RECORD_FROM: Final[str] = (
    "FROM video v JOIN artist a ON a.id = v.artist_id "
    "LEFT JOIN track_ref t ON t.id = v.track_ref_id"
)
_VIDEO_RECORD_SELECT: Final[str] = f"SELECT {_VIDEO_RECORD_COLUMNS} {_VIDEO_RECORD_FROM}"


def load_video(conn: sqlite3.Connection, video_id: str) -> VideoRecord:
    """Load one video with its artist and track, or raise :class:`LookupError`."""
    row = conn.execute(
        f"{_VIDEO_RECORD_SELECT} WHERE v.video_id = ?",
        (video_id,),
    ).fetchone()
    if row is None:
        raise LookupError(f"video {video_id} not found")
    return _video_record(row)


def obtained_videos(conn: sqlite3.Connection) -> tuple[VideoRecord, ...]:
    """Every placed video (``downloaded`` or ``unlinked`` with a path) — the backfill's input."""
    rows = conn.execute(
        f"{_VIDEO_RECORD_SELECT} "
        "WHERE v.status IN ('downloaded', 'unlinked') "
        "AND v.path IS NOT NULL AND v.path <> '' ORDER BY v.video_id"
    ).fetchall()
    return tuple(_video_record(row) for row in rows)


def _video_record(row: sqlite3.Row) -> VideoRecord:
    return VideoRecord(
        video_id=str(row["video_id"]),
        artist_id=int(row["artist_id"]),
        artist_name=str(row["artist_name"]),
        artist_mbid=str(row["artist_mbid"]) if row["artist_mbid"] is not None else None,
        title=str(row["title"]),
        song_title=str(row["song_title"]) if row["song_title"] is not None else None,
        album=str(row["album"]) if row["album"] is not None else None,
        year=int(row["year"]) if row["year"] is not None else None,
        content_type=_content_type(row["content_type"]),
        duration_s=int(row["duration_s"]) if row["duration_s"] is not None else None,
        channel_id=str(row["channel_id"]) if row["channel_id"] is not None else None,
        uploader=str(row["uploader"]) if row["uploader"] is not None else None,
        description=str(row["description"]) if row["description"] is not None else None,
        status=str(row["status"]),
        path=str(row["path"]) if row["path"] is not None else None,
        track_ref_id=int(row["track_ref_id"]) if row["track_ref_id"] is not None else None,
        track_title=str(row["track_title"]) if row["track_title"] is not None else None,
        track_filename=(str(row["track_filename"]) if row["track_filename"] is not None else None),
        track_path=str(row["track_path"]) if row["track_path"] is not None else None,
        track_album=str(row["track_album"]) if row["track_album"] is not None else None,
        track_year=int(row["track_year"]) if row["track_year"] is not None else None,
        track_number=(int(row["track_number"]) if row["track_number"] is not None else None),
        published_at=(str(row["published_at"]) if row["published_at"] is not None else None),
        downloaded_at=(str(row["downloaded_at"]) if row["downloaded_at"] is not None else None),
        quality=str(row["quality"]) if row["quality"] is not None else None,
        episode_number=(int(row["episode_number"]) if row["episode_number"] is not None else None),
        content_class=(str(row["content_class"]) if row["content_class"] is not None else None),
    )


def downloadable_videos(
    conn: sqlite3.Connection,
    *,
    artist_ids: Sequence[int] | None = None,
    limit: int | None = None,
) -> tuple[VideoRecord, ...]:
    """Videos approved for download, respecting the per-artist content-type switches.

    A ``failed`` video is not selected (v0.4.0, owner decision 4A): no sweep, check-now or
    re-discovery re-enqueues it — it waits for an operator Retry on the Problems page.
    """
    clauses = [
        "a.enabled = 1",
        "v.status IN ('discovered', 'queued')",
        "v.decision IN ('auto', 'approved')",
        "(a.only_matched_track = 0 OR v.track_ref_id IS NOT NULL)",
        "(a.max_videos IS NULL OR (SELECT COUNT(*) FROM video v2 "
        "WHERE v2.artist_id = a.id AND v2.status IN ('downloaded', 'unlinked')) < a.max_videos)",
    ]
    parameters: list[object] = []
    if artist_ids:
        placeholders = ", ".join("?" for _ in artist_ids)
        clauses.append(f"v.artist_id IN ({placeholders})")
        parameters.extend(int(artist_id) for artist_id in artist_ids)
    sql = (
        f"SELECT a.content_types AS artist_content_types, {_VIDEO_RECORD_COLUMNS} "
        f"{_VIDEO_RECORD_FROM} "
        f"WHERE {' AND '.join(clauses)} ORDER BY v.artist_id, v.score DESC, v.video_id"
    )
    rows = conn.execute(sql, tuple(parameters)).fetchall()
    records: list[VideoRecord] = []
    for row in rows:
        record = _video_record(row)
        if not _content_type_enabled(row["artist_content_types"], record.content_type):
            continue
        records.append(record)
        if limit is not None and len(records) >= limit:
            break
    return tuple(records)


def _content_type_enabled(raw: object, content_type: ContentType) -> bool:
    if not isinstance(raw, str):
        return True
    try:
        decoded = json.loads(raw)
    except ValueError:
        return True
    if not isinstance(decoded, dict):
        return True
    value = cast("dict[str, object]", decoded).get(content_type)
    return bool(value) if isinstance(value, bool) else True


# --------------------------------------------------------------------------- pacing


def paused(conn: sqlite3.Connection) -> bool:
    """True when the global pause flag is set (``setting`` key ``paused``)."""
    row = conn.execute("SELECT value_json FROM setting WHERE key = 'paused'").fetchone()
    if row is None:
        return False
    try:
        return bool(json.loads(str(row["value_json"])))
    except ValueError:
        return False


def set_paused(conn: sqlite3.Connection, value: bool) -> None:
    """Set or clear the global pause flag."""
    conn.execute(
        "INSERT INTO setting (key, value_json, updated_at) VALUES ('paused', ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, "
        "updated_at = excluded.updated_at",
        ("true" if value else "false", now_iso()),
    )


def pause_queue(
    conn: sqlite3.Connection, *, actor: str, reason: str | None = None, job_id: int | None = None
) -> bool:
    """Pause the queue and record who did it and why; False when it was already paused.

    One conditional upsert decides, so concurrent bot checks record a single pause.
    """
    cursor = conn.execute(
        "INSERT INTO setting (key, value_json, updated_at) VALUES ('paused', 'true', ?) "
        "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, "
        "updated_at = excluded.updated_at WHERE setting.value_json <> 'true'",
        (now_iso(),),
    )
    if cursor.rowcount <= 0:
        return False
    storage.record_event(
        conn,
        kind="queue_paused",
        artist_id=None,
        video_id=None,
        payload={"job_id": job_id, "actor": actor, "reason": reason},
    )
    return True


def resume_queue(conn: sqlite3.Connection, *, actor: str) -> None:
    """Clear the pause flag and record who did it."""
    set_paused(conn, False)
    storage.record_event(
        conn,
        kind="queue_resumed",
        artist_id=None,
        video_id=None,
        payload={"job_id": None, "actor": actor},
    )


def pause_reason(conn: sqlite3.Connection) -> str | None:
    """Why the queue is paused (``bot_check``), or ``None`` for a manual pause or no pause."""
    if not paused(conn):
        return None
    row = conn.execute(
        "SELECT payload_json FROM event WHERE kind = 'queue_paused' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    payload = cast("dict[str, object]", json.loads(str(row["payload_json"])))
    reason = payload.get("reason")
    return reason if isinstance(reason, str) else None


def within_quiet_hours(settings: Settings, moment: datetime | None = None) -> bool:
    """True when ``moment`` (default: now) falls inside ``VIBARR_QUIET_HOURS``."""
    raw = settings.quiet_hours.strip()
    if not raw:
        return False
    try:
        start_raw, end_raw = raw.split("-", 1)
        start_h, start_m = (int(part) for part in start_raw.split(":"))
        end_h, end_m = (int(part) for part in end_raw.split(":"))
    except ValueError:
        return False
    moment = moment or datetime.now(ZoneInfo(settings.timezone))
    local = moment.astimezone(ZoneInfo(settings.timezone))
    start = local.replace(hour=start_h, minute=start_m, second=0, microsecond=0)
    end = local.replace(hour=end_h, minute=end_m, second=0, microsecond=0)
    if start <= end:
        return start <= local < end
    return local >= start or local < end


def downloads_in_last_hour(conn: sqlite3.Connection, moment: datetime | None = None) -> int:
    """Rolling count of videos downloaded in the last hour (``video.downloaded_at``)."""
    cutoff = (moment or datetime.now(UTC)) - timedelta(hours=1)
    row = conn.execute(
        "SELECT COUNT(*) FROM video WHERE downloaded_at IS NOT NULL AND downloaded_at >= ?",
        (cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"),),
    ).fetchone()
    return int(row[0]) if row is not None else 0


def rate_limit_reached(
    settings: Settings, conn: sqlite3.Connection, moment: datetime | None = None
) -> bool:
    """True when the rolling hourly download budget is spent."""
    return downloads_in_last_hour(conn, moment) >= settings.max_downloads_per_hour


BUDGET_LOG_INTERVAL_S: Final[float] = 300.0


@dataclass(frozen=True, slots=True)
class ClaimBudget:
    """How many download jobs may be claimed now, and the numbers behind it."""

    allowed: int
    completed_last_hour: int
    in_flight: int
    concurrency: int
    max_per_hour: int


def in_flight_downloads(conn: sqlite3.Connection) -> int:
    """Download jobs currently ``running`` for a video (claimed by the pool or a CLI sweep).

    The CLI ``sweep`` wrapper job is also a running ``download`` row, but it has no
    ``video_id`` and downloads nothing itself, so it takes no slot and no budget.
    """
    row = conn.execute(
        "SELECT COUNT(*) FROM job WHERE type = 'download' AND state = 'running' "
        "AND payload_json LIKE '%\"video_id\":%'"
    ).fetchone()
    return int(row[0]) if row is not None else 0


def download_claim_budget(
    settings: Settings, conn: sqlite3.Connection, moment: datetime | None = None
) -> ClaimBudget:
    """Exact number of download jobs that may be claimed now.

    ``allowed = min(concurrency - in_flight, max_downloads_per_hour - completed_last_hour
    - in_flight)`` clamped at 0; ``max_downloads_per_hour <= 0`` means no hourly budget
    (free slots only).  Shared by :meth:`DownloadPool.run` and :func:`sweep`.
    """
    completed = downloads_in_last_hour(conn, moment)
    in_flight = in_flight_downloads(conn)
    free_slots = settings.concurrency - in_flight
    if settings.max_downloads_per_hour <= 0:
        allowed = free_slots
    else:
        allowed = min(free_slots, settings.max_downloads_per_hour - completed - in_flight)
    return ClaimBudget(
        allowed=max(0, allowed),
        completed_last_hour=completed,
        in_flight=in_flight,
        concurrency=settings.concurrency,
        max_per_hour=settings.max_downloads_per_hour,
    )


def budget_exhausted(budget: ClaimBudget) -> bool:
    """True when completed-in-window plus in-flight has committed the whole hourly budget."""
    return (
        budget.max_per_hour > 0
        and budget.completed_last_hour + budget.in_flight >= budget.max_per_hour
    )


# --------------------------------------------------------------------------- placement


#: The video is linked to a track that has no file: the share is the right place for it.
NO_TRACK_FILE: Final[str] = "no_track_file"


@dataclass(frozen=True, slots=True)
class TargetPlan:
    """Where a video goes and why (``fallback_reason`` is ``None`` for the requested mode)."""

    mode: str
    directory: Path
    filename: str
    link_path: Path | None = None
    fallback_reason: str | None = None
    unlinked: bool = False


def resolve_target(
    settings: Settings,
    video: VideoRecord,
    *,
    mode_override: str | None = None,
    episode_number: int | None = None,
) -> TargetPlan:
    """Decide the target directory + filename for ``video`` under the configured mode.

    ``mode_override`` lets the dry-run page ask the *same* function what the other modes
    would produce, so the preview and the writer can never drift apart.

    Under ``VIBARR_NFO_PROFILE=plex-series`` every placement under ``VIBARR_MUSICVIDEOS_DIR``
    targets ``<share>/<show>/Season 01/<Artist> - S01E01 - <Song>.mp4`` from the persisted
    episode number (a preview without one uses ``video.episode_number or 1``); inline
    placement with a track is unchanged.  A linked track without a file is a normal share
    placement, not a fallback.
    """
    mode = mode_override or str(settings.output_mode)

    track_dir, track_reason = _track_directory(settings, video)
    artist_dir = settings.musicvideos_dir / naming.show_dirname(video.artist_name)
    if settings.nfo_profile == "plex-series":
        share_dir = artist_dir / naming.SEASON_DIR
        share_name = naming.episode_filename(
            video.artist_name,
            video.song,
            video.content_type,
            episode_number if episode_number is not None else (video.episode_number or 1),
        )
    else:
        share_dir = artist_dir
        share_name = naming.global_filename(video.artist_name, video.song, video.content_type)

    if mode == "inline":
        if track_dir is None or track_reason is not None:
            return TargetPlan(
                mode="global",
                directory=share_dir,
                filename=share_name,
                fallback_reason=(
                    None if track_reason == NO_TRACK_FILE else (track_reason or "no_track")
                ),
                unlinked=track_reason != NO_TRACK_FILE,
            )
        return TargetPlan(
            mode="inline",
            directory=track_dir,
            filename=naming.build_filename(
                "inline", video.track_filename, video.artist_name, video.song, video.content_type
            ),
        )

    if mode == "symlink":
        if track_dir is None or track_reason is not None:
            return TargetPlan(
                mode="global",
                directory=share_dir,
                filename=share_name,
                fallback_reason=(
                    None if track_reason == NO_TRACK_FILE else (track_reason or "no_track")
                ),
                unlinked=track_reason != NO_TRACK_FILE,
            )
        return TargetPlan(
            mode="symlink",
            directory=share_dir,
            filename=share_name,
            link_path=track_dir
            / naming.build_filename(
                "symlink", video.track_filename, video.artist_name, video.song, video.content_type
            ),
        )

    return TargetPlan(mode="global", directory=share_dir, filename=share_name)


def _resolve_placement(
    settings: Settings,
    conn: sqlite3.Connection,
    video: VideoRecord,
    *,
    mode_override: str | None = None,
) -> TargetPlan:
    """``resolve_target`` plus the persisted episode-number allocation for ``plex-series``.

    A share placement under ``plex-series`` allocates (or reads) the persisted episode number
    through :func:`vibarr.series.ensure_episode_number`; inline placements with a track never
    allocate.
    """
    plan = resolve_target(settings, video, mode_override=mode_override)
    if settings.nfo_profile != "plex-series" or plan.mode not in {"global", "symlink"}:
        return plan
    number = series.ensure_episode_number(conn, video)
    if number == (video.episode_number or 1):
        return plan
    return resolve_target(settings, video, mode_override=mode_override, episode_number=number)


def nfo_profile(settings: Settings, target: Path) -> NfoProfile:
    """The configured share profile for in-share targets, else ``kodi`` (inline always kodi)."""
    profile = settings.nfo_profile
    if profile in {"plex", "plex-series"} and storage.is_within(settings.musicvideos_dir, target):
        return profile
    return "kodi"


def _track_directory(settings: Settings, video: VideoRecord) -> tuple[Path | None, str | None]:
    """``(album directory, None)`` when inline placement is safe, else ``(None, reason)``."""
    if video.track_ref_id is None:
        return None, "no_track"
    if not video.track_filename or not video.track_path:
        return None, NO_TRACK_FILE
    track_path = Path(video.track_path)
    if not storage.is_within(settings.music_dir, track_path):
        return None, "path_parity"
    if not track_path.is_file():
        return None, "track_file_missing"
    directory = track_path.parent
    if not os.access(directory, os.W_OK):
        return None, "album_dir_not_writable"
    return directory, None


# --------------------------------------------------------------------------- dry run

#: Every placement mode the dry-run page previews (plan §0.7).
PLACEMENT_MODES: Final[tuple[str, ...]] = ("inline", "global", "symlink")


@dataclass(frozen=True, slots=True)
class DryRunPlan:
    """One mode's answer for one video: exactly what the writer would produce."""

    mode: str
    directory: str
    filename: str
    absolute_path: str
    token: str
    unlinked: bool = False
    fallback_reason: str | None = None
    link_path: str | None = None

    def as_dict(self) -> dict[str, object]:
        """JSON-ready shape for the API and the UI table."""
        return {
            "mode": self.mode,
            "directory": self.directory,
            "filename": self.filename,
            "absolute_path": self.absolute_path,
            "token": self.token,
            "unlinked": self.unlinked,
            "fallback_reason": self.fallback_reason,
            "link_path": self.link_path,
        }


@dataclass(frozen=True, slots=True)
class DryRunEntry:
    """One pending video with its plan for every mode — nothing is written."""

    video_id: str
    artist_id: int
    artist_name: str
    title: str
    song_title: str
    content_type: str
    track_ref_id: int | None
    track_title: str | None
    plans: dict[str, DryRunPlan]

    def as_dict(self) -> dict[str, object]:
        """JSON-ready shape; ``plans`` is keyed by mode."""
        return {
            "video_id": self.video_id,
            "artist_id": self.artist_id,
            "artist": self.artist_name,
            "title": self.title,
            "song_title": self.song_title,
            "content_type": self.content_type,
            "track_ref_id": self.track_ref_id,
            "track_title": self.track_title,
            "track_match": self.track_ref_id is not None,
            "plans": {mode: plan.as_dict() for mode, plan in self.plans.items()},
        }


def dry_run(
    settings: Settings,
    conn: sqlite3.Connection,
    *,
    artist_ids: Sequence[int] | None = None,
    modes: Sequence[str] = PLACEMENT_MODES,
    limit: int | None = 200,
) -> tuple[DryRunEntry, ...]:
    """The exact target filename and absolute path for every pending video, per mode.

    This is the safety surface: it runs the *same* :func:`resolve_target` the writer runs,
    with the mode forced, so a preview can never disagree with a placement.  It touches no
    file — :func:`resolve_target` only reads paths and permissions.

    ``token`` is the trailing token the plan's filename carries: ``""`` for the tokenless
    music-videos share, the content-type token for inline names.  Under ``plex-series`` the
    series share plan previews the persisted episode number, or the next free number for an
    unplaced video — nothing is written.
    """
    entries: list[DryRunEntry] = []
    for video in downloadable_videos(conn, artist_ids=artist_ids, limit=limit):
        plans: dict[str, DryRunPlan] = {}
        episode_number = series.pending_episode_number(conn, video)
        for mode in modes:
            plan = resolve_target(
                settings, video, mode_override=mode, episode_number=episode_number
            )
            plans[mode] = DryRunPlan(
                mode=plan.mode,
                directory=str(plan.directory),
                filename=plan.filename,
                absolute_path=str(plan.directory / plan.filename),
                token=(
                    ""
                    if plan.mode in {"global", "symlink"}
                    else naming.token_for(video.content_type)
                ),
                unlinked=plan.unlinked,
                fallback_reason=plan.fallback_reason,
                link_path=str(plan.link_path) if plan.link_path is not None else None,
            )
        entries.append(
            DryRunEntry(
                video_id=video.video_id,
                artist_id=video.artist_id,
                artist_name=video.artist_name,
                title=video.title,
                song_title=video.song,
                content_type=str(video.content_type),
                track_ref_id=video.track_ref_id,
                track_title=video.track_title,
                plans=plans,
            )
        )
    return tuple(entries)


# --------------------------------------------------------------------------- engine


def _staged_media(staging: Path, video_id: str) -> Path | None:
    """A complete staged mp4 (no ``.part`` in flight), else ``None``.

    yt-dlp writes per-format part files (``<id>.f137.mp4.part``) when the ladder picks a
    separate video+audio pair, so *any* leftover ``.part`` for this id means "not complete".
    """
    candidate = staging / f"{video_id}.mp4"
    if candidate.is_file() and not _staging_has_part(staging, video_id):
        return candidate
    return None


def _staging_has_part(staging: Path, video_id: str) -> bool:
    """True when a partial download for ``video_id`` is present in staging."""
    return any(path.name.endswith(".part") for path in staging.glob(f"{video_id}*"))


def _info_json(staging: Path, video_id: str) -> dict[str, object]:
    path = staging / f"{video_id}.info.json"
    try:
        decoded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return cast("dict[str, object]", decoded) if isinstance(decoded, dict) else {}


def _quality_from_info(info: Mapping[str, object]) -> str | None:
    height = info.get("height")
    if isinstance(height, int) and height > 0:
        return f"{height}p"
    return None


def release_date(info: Mapping[str, object]) -> str | None:
    """``upload_date`` (``YYYYMMDD``) from a yt-dlp info JSON as ``YYYY-MM-DD``."""
    raw = info.get("upload_date")
    if isinstance(raw, str) and len(raw) == 8 and raw.isdigit():
        return f"{raw[0:4]}-{raw[4:6]}-{raw[6:8]}"
    return None


def _remux_faststart(
    path: Path,
    *,
    runner: Runner | None = None,
) -> Path:
    """Lossless ``-c copy -movflags +faststart`` remux; replaces ``path`` in place."""
    ffmpeg = "ffmpeg" if runner is not None else shutil.which("ffmpeg")
    if ffmpeg is None:
        raise DownloadError(None, "ffmpeg is unavailable: cannot guarantee faststart")
    fixed = path.with_name(path.stem + ".faststart.mp4")
    argv = (
        ffmpeg,
        "-y",
        "-v",
        "error",
        "-i",
        str(path),
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        str(fixed),
    )
    if runner is None:
        completed = subprocess.run(  # noqa: S603 - argv built locally
            list(argv), capture_output=True, text=True, timeout=600, check=False
        )
        outcome = ProcessOutcome(completed.returncode, completed.stdout, completed.stderr or "")
    else:
        outcome = runner(argv, 600.0)
    if outcome.returncode != 0 or not fixed.is_file():
        fixed.unlink(missing_ok=True)
        raise DownloadError(None, f"faststart remux failed: {_excerpt(outcome.tail)}")
    os.replace(fixed, path)
    return path


def _ensure_faststart(
    path: Path,
    *,
    runner: Runner | None = None,
) -> None:
    """Verify ``moov`` precedes ``mdat``, remuxing when it does not."""
    try:
        faststart_ok, order = faststart.check(path)
    except ValueError as exc:
        raise DownloadError(None, f"unreadable mp4: {exc}") from exc
    if faststart_ok:
        return
    logger.info(
        "remuxing for faststart",
        extra={"event": "faststart_remux", "boxes": list(order)},
    )
    _remux_faststart(path, runner=runner)


def _bot_check_may_fall_back(settings: Settings, outcome: ProcessOutcome) -> bool:
    """True when ``auto`` mode hit a bot check and has not yet tried the fallback client.

    Any other failure class keeps the M3 behaviour (classified, never retried here), and an
    explicitly pinned client is never silently overridden.
    """
    return (
        settings.ytdlp_player_client == AUTO_PLAYER_CLIENT
        and classify_failure(outcome.tail) == "bot_check"
    )


def _run_download(
    settings: Settings,
    video: VideoRecord,
    *,
    adapter: YtDlpAdapter,
    ffmpeg_runner: Runner | None,
) -> Path:
    """Ensure a staged mp4 exists for ``video`` and return it."""
    staging = settings.staging_dir / video.video_id
    staged = _staged_media(staging, video.video_id)
    if staged is not None:
        logger.info(
            "resuming from a staged file",
            extra={"event": "download_resume_staged", "video_id": video.video_id},
        )
        _ensure_faststart(staged, runner=ffmpeg_runner)
        return staged

    staging.mkdir(parents=True, exist_ok=True)
    cookies = cookies_session_copy(settings)
    argv = build_download_argv(settings, video.video_id, cookies=cookies)
    outcome = adapter.run(argv, timeout_s=DOWNLOAD_TIMEOUT_S)
    if outcome.returncode != 0 and _bot_check_may_fall_back(settings, outcome):
        logger.warning(
            "bot check with the default player client; retrying once with the fallback client",
            extra={
                "event": "ytdlp_player_client_fallback",
                "video_id": video.video_id,
                "player_client": FALLBACK_PLAYER_CLIENT,
            },
        )
        fallback = build_download_argv(
            settings,
            video.video_id,
            cookies=cookies,
            player_client=FALLBACK_PLAYER_CLIENT,
        )
        outcome = adapter.run(fallback, timeout_s=DOWNLOAD_TIMEOUT_S)
    if outcome.returncode != 0:
        text = outcome.tail
        error_class = classify_failure(text)
        if error_class == "bot_check":
            raise DownloadError("bot_check", BOT_CHECK_HELP)
        if ARCHIVE_SKIP_MARKER in text:
            raise DownloadError(
                None,
                "yt-dlp recorded this video in the archive but staging holds no file; "
                "clear its line in the archive to re-fetch",
            )
        message = _excerpt(text) or f"yt-dlp exited {outcome.returncode}"
        raise DownloadError(error_class, message)
    staged = _staged_media(staging, video.video_id)
    if staged is None:
        raise DownloadError("no_stream", "yt-dlp exited 0 but produced no mp4 in staging")
    logger.debug(
        "yt-dlp output",
        extra={"event": "ytdlp_output", "video_id": video.video_id, "tail": outcome.tail},
    )
    _ensure_faststart(staged, runner=ffmpeg_runner)
    return staged


def _sidecars(staging: Path, video_id: str, target: Path) -> tuple[Path, ...]:
    """Copy ``.info.json`` and ``.description`` beside the placed video."""
    stem = target.with_name(target.stem)
    written: list[Path] = []
    for suffix, destination in (
        (".info.json", stem.with_name(stem.name + ".info.json")),
        (".description", stem.with_name(stem.name + ".description")),
    ):
        source = staging / f"{video_id}{suffix}"
        if not source.is_file():
            continue
        storage.atomic_copy(source, destination)
        written.append(destination)
    return tuple(written)


def _imvdb_director(
    settings: Settings,
    video: VideoRecord,
    *,
    adapter: DirectorSource | None = None,
) -> str | None:
    """Look up the director through IMVDb when the source is enabled; best effort."""
    if not settings.imvdb_enabled or not video.artist_mbid or settings.imvdb_entity_csv is None:
        return None
    try:
        entities = entity_id_map(settings.imvdb_entity_csv)
        entity_id = entities.get(video.artist_mbid)
        if entity_id is None:
            return None
        source: DirectorSource = adapter or ImvdbAdapter(
            HttpJsonTransport(timeout_s=30.0), settings.imvdb_key
        )
        if not settings.imvdb_key and adapter is None:
            return None
        for entry in source.artist_videos(entity_id):
            if entry.youtube_id == video.video_id:
                return entry.director
    except Exception as exc:  # noqa: BLE001 - a metadata lookup never fails a download
        logger.warning(
            "imvdb director lookup failed",
            extra={"event": "imvdb_lookup_failed", "error_type": type(exc).__name__},
        )
    return None


def assemble_metadata(
    video: VideoRecord,
    *,
    release_date: str | None,
    director: str | None,
    downloaded_at: str | None,
    quality: str | None,
) -> nfo.Metadata:
    """The one metadata assembly every sidecar profile, tag write and JSON view is built from."""
    return nfo.Metadata(
        video_id=video.video_id,
        title=video.title,
        artist=video.artist_name,
        song_title=video.song,
        content_type=video.content_type,
        album=video.album or video.track_album,
        album_artist=video.artist_name,
        year=video.year or video.track_year,
        track_number=video.track_number,
        director=director,
        release_date=release_date,
        summary=nfo.clean_summary(video.description),
        source_url=f"https://www.youtube.com/watch?v={video.video_id}",
        channel=video.uploader or video.channel_id,
        downloaded_at=downloaded_at,
        quality=quality,
        artist_mbid=video.artist_mbid,
        episode_number=video.episode_number,
    )


def _metadata(
    settings: Settings,
    video: VideoRecord,
    target: Path,
    info: Mapping[str, object],
    *,
    downloaded_at: str,
    quality: str | None,
    imvdb_adapter: DirectorSource | None,
) -> nfo.Metadata:
    return assemble_metadata(
        video,
        release_date=release_date(info),
        director=_imvdb_director(settings, video, adapter=imvdb_adapter),
        downloaded_at=downloaded_at,
        quality=quality,
    )


def record_placement(
    conn: sqlite3.Connection,
    video: VideoRecord,
    plan: TargetPlan,
    target: Path,
    *,
    created: bool,
) -> None:
    storage.record_event(
        conn,
        kind="file_placed",
        artist_id=video.artist_id,
        video_id=video.video_id,
        payload={
            "mode": plan.mode,
            "video_id": video.video_id,
            "track_ref_id": video.track_ref_id,
            "track_prefix": naming.track_prefix(video.track_filename)
            if video.track_filename
            else None,
            "song_title": video.song,
            "content_type": video.content_type,
            "token": (
                "" if plan.mode in {"global", "symlink"} else naming.token_for(video.content_type)
            ),
            "final_path": str(target),
            "link_path": str(plan.link_path) if plan.link_path else None,
            "fallback_reason": plan.fallback_reason,
            "job_id": _job_id(),
            "replaced_existing": created,
        },
    )


def _record_fallback(
    conn: sqlite3.Connection,
    settings: Settings,
    video: VideoRecord,
    plan: TargetPlan,
) -> None:
    if plan.fallback_reason is None:
        return
    storage.record_event(
        conn,
        kind="placement_fallback",
        artist_id=video.artist_id,
        video_id=video.video_id,
        payload={
            "reason": plan.fallback_reason,
            "requested_mode": str(settings.output_mode),
            "placed_mode": plan.mode,
            "track_ref_id": video.track_ref_id,
            "track_path": video.track_path,
            "final_path": str(plan.directory / plan.filename),
            "job_id": _job_id(),
        },
    )
    logger.warning(
        "inline placement refused; falling back to the global layout",
        extra={
            "event": "placement_fallback",
            "video_id": video.video_id,
            "reason": plan.fallback_reason,
        },
    )


#: Targets being written by this process (target path -> video id), guarded by the lock.
_placing_lock = threading.Lock()
_placing: dict[str, str] = {}


def _conflicting_owner(conn: sqlite3.Connection, video_id: str, target: Path) -> str | None:
    """The other video Vibarr placed at ``target``, or ``None`` when it may be written.

    The row's ``path`` is checked first, then the newest ``file_placed`` event, which exists
    even when a crash hit before the row was updated.  A missing target has no owner.
    """
    if not os.path.lexists(target):
        return None
    row = conn.execute(
        "SELECT video_id FROM video WHERE path = ? AND video_id <> ? LIMIT 1",
        (str(target), video_id),
    ).fetchone()
    if row is not None:
        return str(row["video_id"])
    placed = conn.execute(
        "SELECT video_id FROM event WHERE kind = 'file_placed' "
        "AND json_extract(payload_json, '$.final_path') = ? ORDER BY id DESC LIMIT 1",
        (str(target),),
    ).fetchone()
    if placed is None or placed["video_id"] is None or str(placed["video_id"]) == video_id:
        return None
    return str(placed["video_id"])


def _conflict_error(owner: str, target: Path) -> DownloadError:
    return DownloadError(
        "target_conflict",
        f"{target.name} already belongs to video {owner}; nothing was overwritten. "
        "Ignore this video, or remove or relink the other one, then retry",
    )


@contextmanager
def _claim_target(conn: sqlite3.Connection, video_id: str, target: Path) -> Iterator[None]:
    """Reserve ``target`` while it is written; raise ``target_conflict`` if another owns it."""
    key = str(target)
    with _placing_lock:
        owner = _placing.get(key)
        if owner is None or owner == video_id:
            owner = _conflicting_owner(conn, video_id, target)
        if owner is not None:
            raise _conflict_error(owner, target)
        _placing[key] = video_id
    try:
        yield
    finally:
        with _placing_lock:
            _placing.pop(key, None)


def download_video(
    settings: Settings,
    conn: sqlite3.Connection,
    video_id: str,
    *,
    adapter: YtDlpAdapter | None = None,
    ffmpeg_runner: Runner | None = None,
    imvdb_adapter: DirectorSource | None = None,
) -> DownloadOutcome:
    """Download, verify and place one video; returns the outcome without touching the job."""
    video = load_video(conn, video_id)
    adapter = adapter or YtDlpAdapter(settings)

    # 1. Idempotency on the recorded path: a file we already placed is never re-fetched.
    if video.path and Path(video.path).is_file():
        conn.execute(
            "UPDATE video SET status = ?, updated_at = ? WHERE video_id = ?",
            (
                "downloaded" if video.track_ref_id else "unlinked",
                now_iso(),
                video.video_id,
            ),
        )
        storage.record_event(
            conn,
            kind="idempotent_skip",
            artist_id=video.artist_id,
            video_id=video.video_id,
            payload={"path": video.path, "previous_status": video.status},
        )
        conn.commit()
        return DownloadOutcome(
            video_id=video.video_id,
            outcome="already",
            path=Path(video.path),
            yt_dlp_version=adapter.version(),
        )

    # 2. Idempotency on yt-dlp's archive when nothing was staged (a crash before placement
    #    cannot recover from the archive alone — it is reported, never silently ignored).
    staging = settings.staging_dir / video.video_id
    if (
        archive_contains(settings.archive_path, video.video_id)
        and _staged_media(staging, video.video_id) is None
        and not _staging_has_part(staging, video.video_id)
    ):
        storage.record_event(
            conn,
            kind="archive_skip",
            artist_id=video.artist_id,
            video_id=video.video_id,
            payload={"archive": str(settings.archive_path)},
        )
        logger.warning(
            "video listed in the download archive but not staged; not re-fetching",
            extra={"event": "archive_skip", "video_id": video.video_id},
        )
        record_failure(conn, video.video_id, None, ARCHIVE_HIT_HELP)
        return DownloadOutcome(video_id=video.video_id, outcome="archived")

    preview = resolve_target(settings, video)
    if settings.nfo_profile != "plex-series" or preview.mode == "inline":
        early_target = preview.directory / preview.filename
        early_owner = _conflicting_owner(conn, video.video_id, early_target)
        if early_owner is not None:
            raise _conflict_error(early_owner, early_target)

    version = adapter.version()
    staged = _run_download(settings, video, adapter=adapter, ffmpeg_runner=ffmpeg_runner)

    plan = _resolve_placement(settings, conn, video)
    if settings.nfo_profile == "plex-series":
        video = load_video(conn, video.video_id)
    _record_fallback(conn, settings, video, plan)
    target = plan.directory / plan.filename
    info = _info_json(staging, video.video_id)
    quality = _quality_from_info(info)
    downloaded_at = now_iso()
    metadata = _metadata(
        settings,
        video,
        target,
        info,
        downloaded_at=downloaded_at,
        quality=quality,
        imvdb_adapter=imvdb_adapter,
    )
    with _claim_target(conn, video.video_id, target):
        existed = storage.place_file(
            staged,
            target,
            finish=(lambda part: nfo.embed_metadata(part, metadata))
            if settings.write_nfo
            else None,
        )
        record_placement(conn, video, plan, target, created=existed)

    if plan.link_path is not None and plan.link_path != target:
        _place_symlink(conn, video, target, plan.link_path)

    if settings.write_nfo:
        profile = nfo_profile(settings, target)
        thumbnail = _first_existing(staging, video.video_id, (".jpg", ".webp", ".png"))
        if profile == "plex-series":
            nfo.write_series_sidecars(settings, conn, video.artist_id, target, metadata, thumbnail)
        else:
            nfo.write_nfo(target, metadata, profile=profile)
            nfo.write_artwork(
                target,
                thumbnail,
                folder_art=profile == "kodi"
                and storage.is_within(settings.musicvideos_dir, target),
                profile=profile,
            )

    _sidecars(staging, video.video_id, target)
    reclassify.record_placement_classification(conn, video.video_id, video.title, target)
    _clear_staging(staging)

    size = target.stat().st_size
    status = "unlinked" if plan.unlinked or video.track_ref_id is None else "downloaded"
    conn.execute(
        "UPDATE video SET status = ?, path = ?, size_bytes = ?, quality = ?, "
        "yt_dlp_version = ?, downloaded_at = ?, error_class = NULL, error_message = NULL, "
        "failed_at = NULL, ignored_at = NULL, failure_count = 0, updated_at = ? "
        "WHERE video_id = ?",
        (status, str(target), size, quality, version, downloaded_at, downloaded_at, video.video_id),
    )
    storage.record_event(
        conn,
        kind="download_finished",
        artist_id=video.artist_id,
        video_id=video.video_id,
        payload={
            "outcome": "changed" if existed else "new",
            "path": str(target),
            "size_bytes": size,
            "quality": quality,
            "mode": plan.mode,
            "yt_dlp_version": version,
        },
    )
    conn.commit()
    logger.info(
        "download finished",
        extra={
            "event": "download_finished",
            "video_id": video.video_id,
            "mode": plan.mode,
            "path": str(target),
            "size_bytes": size,
            "quality": quality,
            "yt_dlp_version": version,
            "replaced_existing": existed,
        },
    )
    return DownloadOutcome(
        video_id=video.video_id,
        outcome="changed" if existed else "new",
        path=target,
        size_bytes=size,
        quality=quality,
        yt_dlp_version=version,
    )


def _first_existing(staging: Path, video_id: str, suffixes: Iterable[str]) -> Path | None:
    for suffix in suffixes:
        candidate = staging / f"{video_id}{suffix}"
        if candidate.is_file():
            return candidate
    return None


def _link_conflict(
    conn: sqlite3.Connection, video_id: str, target: Path, link_path: Path
) -> str | None:
    """Why ``link_path`` must be left alone, or ``None`` when it may be (re)created."""
    if not link_path.is_symlink():
        return "real_file" if link_path.exists() else None
    destination = link_path.parent / os.readlink(link_path)
    if destination == target:
        return None
    owner = _conflicting_owner(conn, video_id, destination)
    return f"video {owner}" if owner is not None else None


def _place_symlink(
    conn: sqlite3.Connection, video: VideoRecord, target: Path, link_path: Path
) -> None:
    """Drop the inline-named symlink into the album directory (symlink mode).

    A real file, or a link to another video's file, at ``link_path`` is left alone.
    """
    try:
        link_path.parent.mkdir(parents=True, exist_ok=True)
        with _placing_lock:
            reason = _link_conflict(conn, video.video_id, target, link_path)
            if reason is None:
                if link_path.is_symlink():
                    link_path.unlink()
                link_path.symlink_to(target)
    except OSError:
        logger.warning(
            "could not create the inline symlink",
            extra={"event": "symlink_failed", "video_id": video.video_id, "path": str(link_path)},
        )
        reason = "os_error"
    else:
        if reason is not None:
            logger.warning(
                "inline symlink skipped: the name is taken",
                extra={
                    "event": "symlink_failed",
                    "video_id": video.video_id,
                    "path": str(link_path),
                },
            )
    if reason is not None:
        storage.record_event(
            conn,
            kind="symlink_failed",
            artist_id=video.artist_id,
            video_id=video.video_id,
            payload={"link_path": str(link_path), "target": str(target), "reason": reason},
        )
        return
    storage.record_event(
        conn,
        kind="symlink_created",
        artist_id=video.artist_id,
        video_id=video.video_id,
        payload={"link_path": str(link_path), "target": str(target)},
    )


def _clear_staging(staging: Path) -> None:
    """Remove a staging directory after a successful placement (ours by construction)."""
    try:
        shutil.rmtree(staging, ignore_errors=True)
    except OSError:  # pragma: no cover - ignore_errors already swallows this
        logger.warning("could not clear staging", extra={"event": "staging_clear_failed"})


def relink_move(settings: Settings, conn: sqlite3.Connection, video_id: str) -> Path | None:
    """Move an already-placed video to its new (inline) target after a relink (plan §M3.2).

    The move runs under the same atomic rule as placement: copy to the new ``.part``, replace,
    then remove the old file — which is a file Vibarr placed, so removing it is allowed even
    inside an album directory — and both sides are logged with the naming inputs.
    """
    video = load_video(conn, video_id)
    if not video.path:
        return None
    current = Path(video.path)
    if not current.is_file():
        return None
    plan = _resolve_placement(settings, conn, video)
    target = plan.directory / plan.filename
    if target == current:
        return None
    obtained_status = "downloaded" if video.track_ref_id is not None else "unlinked"
    try:
        with _claim_target(conn, video_id, target):
            _record_fallback(conn, settings, video, plan)
            storage.move_placed_file(
                settings,
                conn,
                current,
                target,
                artist_id=video.artist_id,
                video_id=video_id,
                reason="relink",
            )
            for suffix in (".nfo", "-thumb.jpg", ".info.json", ".description"):
                old_sidecar = current.with_name(current.stem + suffix)
                if not old_sidecar.is_file():
                    continue
                try:
                    os.replace(old_sidecar, target.with_name(target.stem + suffix))
                except OSError:
                    logger.warning(
                        "could not move sidecar after relink",
                        extra={"event": "sidecar_move_failed", "video_id": video_id},
                    )
            record_placement(conn, video, plan, target, created=False)
    except DownloadError as exc:
        storage.record_event(
            conn,
            kind="placement_conflict",
            artist_id=video.artist_id,
            video_id=video_id,
            payload={"path": str(current), "target": str(target), "message": str(exc)},
        )
        conn.execute(
            "UPDATE video SET status = ?, updated_at = ? WHERE video_id = ?",
            (obtained_status, now_iso(), video_id),
        )
        conn.commit()
        logger.warning(
            "relink refused: the target belongs to another video",
            extra={"event": "placement_conflict", "video_id": video_id, "path": str(current)},
        )
        return None
    conn.execute(
        "UPDATE video SET path = ?, status = ?, updated_at = ? WHERE video_id = ?",
        (
            str(target),
            obtained_status,
            now_iso(),
            video_id,
        ),
    )
    conn.commit()
    logger.info(
        "relink moved the file",
        extra={
            "event": "relink_move",
            "video_id": video_id,
            "from": str(current),
            "to": str(target),
        },
    )
    return target


def record_failure(
    conn: sqlite3.Connection, video_id: str, error_class: FailureClass | None, message: str
) -> None:
    """Mark the video failed with its class so the UI can explain the retry.

    ``error_message`` stores the message truncated to 500 characters, ``failed_at`` the UTC
    timestamp and ``failure_count`` is incremented on every failed attempt.
    """
    now = now_iso()
    conn.execute(
        "UPDATE video SET status = 'failed', error_class = ?, error_message = ?, failed_at = ?, "
        "failure_count = failure_count + 1, updated_at = ? WHERE video_id = ?",
        (error_class, (message or "")[:500], now, now, video_id),
    )
    row = conn.execute("SELECT artist_id FROM video WHERE video_id = ?", (video_id,)).fetchone()
    storage.record_event(
        conn,
        kind="download_failed",
        artist_id=int(row["artist_id"]) if row is not None else None,
        video_id=video_id,
        payload={"error_class": error_class, "message": message[:500]},
    )
    conn.commit()


# --------------------------------------------------------------------------- queue


def pending_download_job(conn: sqlite3.Connection, video_id: str) -> int | None:
    """The id of this video's queued, running or retry-waiting download job, if one exists."""
    row = conn.execute(
        "SELECT id FROM job WHERE type = 'download' AND (state IN ('queued', 'running') "
        "OR (state = 'failed' AND attempts < max_attempts)) AND payload_json LIKE ? LIMIT 1",
        (f'%"video_id": "{video_id}"%',),
    ).fetchone()
    return int(row["id"]) if row is not None else None


def mark_retry_state(conn: sqlite3.Connection, video_id: str, *, actor: str = "user") -> bool:
    """Put a failed/ignored video back to ``queued`` and clear its failure/ignore fields.

    Shared by ``POST /api/videos/{id}/retry`` and the queue's job retry so both paths agree.
    Returns True when the video row changed.  The caller commits.
    """
    now = now_iso()
    cursor = conn.execute(
        "UPDATE video SET status = 'queued', error_class = NULL, error_message = NULL, "
        "failed_at = NULL, ignored_at = NULL, decision = COALESCE(decision, 'approved'), "
        "updated_at = ? WHERE video_id = ? AND status IN ('failed', 'ignored')",
        (now, video_id),
    )
    conn.execute(
        "UPDATE candidate SET status = 'approved', decided_at = ?, decided_by = ?, updated_at = ? "
        "WHERE video_id = ? AND status = 'pending' AND artist_id = "
        "(SELECT artist_id FROM video WHERE video_id = ?)",
        (now, actor, now, video_id, video_id),
    )
    return cursor.rowcount > 0


#: Download jobs for official music videos outrank everything else (VIBARR-8).
OFFICIAL_VIDEO_PRIORITY: Final[int] = 10


def download_job_priority(content_class: str | None) -> int:
    """``job.priority`` for one download: 10 for ``official_music_video``, else 0."""
    return OFFICIAL_VIDEO_PRIORITY if content_class == "official_music_video" else 0


def enqueue_download_jobs(
    conn: sqlite3.Connection, videos: Sequence[VideoRecord], *, priority: int = 0
) -> list[int]:
    """Enqueue one ``download`` job per video, skipping ids that already have a pending job.

    ``priority`` is the base for every job; an ``official_music_video`` row is promoted to
    at least :data:`OFFICIAL_VIDEO_PRIORITY` (10) whatever the base.
    """
    enqueued: list[int] = []
    for video in videos:
        if pending_download_job(conn, video.video_id) is not None:
            continue
        job_priority = max(priority, download_job_priority(video.content_class))
        job_id = worker.enqueue(
            conn, "download", {"video_id": video.video_id}, priority=job_priority
        )
        conn.execute(
            "UPDATE video SET status = 'queued', updated_at = ? WHERE video_id = ?",
            (now_iso(), video.video_id),
        )
        enqueued.append(job_id)
    conn.commit()
    return enqueued


def cancel_queued_download_jobs(
    conn: sqlite3.Connection,
    video_ids: Sequence[str],
    *,
    error: str = "held as non-official content",
) -> int:
    """Cancel only ``queued`` download jobs for ``video_ids``; returns the cancelled count.

    Mirrors the ``payload_json LIKE`` convention of :func:`pending_download_job`; running,
    done, failed, dead and already-cancelled jobs are never touched.  The caller commits.
    """
    now = now_iso()
    cancelled = 0
    for video_id in video_ids:
        cursor = conn.execute(
            "UPDATE job SET state = 'cancelled', error = ?, updated_at = ? "
            "WHERE type = 'download' AND state = 'queued' AND payload_json LIKE ?",
            (error, now, f'%"video_id": "{video_id}"%'),
        )
        cancelled += cursor.rowcount
    return cancelled


def cancel_refused_download_jobs(conn: sqlite3.Connection, video_id: str, *, error: str) -> int:
    """Cancel the ``queued`` and ``failed`` (retrying) download jobs of a refused video."""
    cursor = conn.execute(
        "UPDATE job SET state = 'cancelled', error = ?, next_attempt_at = NULL, updated_at = ? "
        "WHERE type = 'download' AND state IN ('queued', 'failed') AND payload_json LIKE ?",
        (error, now_iso(), f'%"video_id": "{video_id}"%'),
    )
    return cursor.rowcount


def _cancel_if_refused(conn: sqlite3.Connection, job_id: int, video_id: str) -> bool:
    """Cancel a claimed job whose video was rejected or ignored; True when it was."""
    row = conn.execute(
        "SELECT status, decision FROM video WHERE video_id = ?", (video_id,)
    ).fetchone()
    if row is None:
        return False
    rejected = row["decision"] == "rejected" or row["status"] == "rejected"
    if not rejected and row["status"] != "ignored":
        return False
    reason = "rejected" if rejected else "ignored"
    now = now_iso()
    conn.execute(
        "UPDATE job SET state = 'cancelled', error = ?, next_attempt_at = NULL, updated_at = ? "
        "WHERE id = ?",
        (f"video is {reason}", now, job_id),
    )
    if rejected:
        conn.execute(
            "UPDATE video SET status = 'rejected', updated_at = ? WHERE video_id = ? "
            "AND status IN ('discovered', 'queued', 'failed', 'downloading')",
            (now, video_id),
        )
    storage.record_event(
        conn,
        kind="job_cancelled",
        artist_id=None,
        video_id=video_id,
        payload={"job_id": job_id, "actor": "system", "reason": reason},
    )
    conn.commit()
    return True


def _claimed_download_jobs(conn: sqlite3.Connection, limit: int) -> list[tuple[int, str]]:
    """Claim up to ``limit`` queued download jobs (atomic per row) and return their ids."""
    claimed: list[tuple[int, str]] = []
    while len(claimed) < limit:
        due = now_iso()
        row = conn.execute(
            "UPDATE job SET state = 'running', attempts = attempts + 1, updated_at = ? "
            "WHERE id = (SELECT id FROM job WHERE type = 'download' AND (state = 'queued' "
            "OR (state = 'failed' AND next_attempt_at IS NOT NULL AND next_attempt_at <= ?)) "
            "AND attempts < max_attempts ORDER BY priority DESC, id ASC LIMIT 1) "
            "RETURNING id, payload_json",
            (due, due),
        ).fetchone()
        if row is None:
            break
        payload: Mapping[str, object] = {}
        try:
            decoded = json.loads(str(row["payload_json"]))
            if isinstance(decoded, dict):
                payload = cast("dict[str, object]", decoded)
        except ValueError:
            payload = {}
        video_id = payload.get("video_id")
        if not isinstance(video_id, str):
            worker.fail_job(conn, int(row["id"]), "download job without a video_id")
            continue
        if _cancel_if_refused(conn, int(row["id"]), video_id):
            continue
        conn.commit()
        claimed.append((int(row["id"]), video_id))
    return claimed


def _run_claimed_job(
    settings: Settings,
    job_id: int,
    video_id: str,
    *,
    adapter: YtDlpAdapter | None,
    ffmpeg_runner: Runner | None,
    imvdb_adapter: DirectorSource | None,
) -> DownloadOutcome:
    """Execute one claimed download job on its own connection (called from a pool thread)."""
    conn = db.connect(settings.db_path)
    try:
        with job_context(str(job_id)):
            track_rule.refuse_download(settings, conn, video_id)
            started = conn.execute(
                "UPDATE video SET status = 'downloading', updated_at = ? WHERE video_id = ? "
                "AND status NOT IN ('rejected', 'ignored') "
                "AND COALESCE(decision, '') <> 'rejected'",
                (now_iso(), video_id),
            )
            conn.commit()
            if started.rowcount == 0 and _cancel_if_refused(conn, job_id, video_id):
                return DownloadOutcome(video_id=video_id, outcome="cancelled")
            try:
                outcome = download_video(
                    settings,
                    conn,
                    video_id,
                    adapter=adapter,
                    ffmpeg_runner=ffmpeg_runner,
                    imvdb_adapter=imvdb_adapter,
                )
            except DownloadError as exc:
                record_failure(conn, video_id, exc.error_class, str(exc))
                # Pause before the job row is released: until then the pool still counts
                # this slot as in flight, so it cannot claim a replacement.
                auto_paused = exc.error_class == "bot_check" and pause_queue(
                    conn, actor="system", reason="bot_check", job_id=job_id
                )
                if exc.retryable:
                    worker.fail_job(conn, job_id, f"{exc.error_class or 'error'}: {exc}")
                else:
                    worker.kill_job(conn, job_id, f"{exc.error_class or 'error'}: {exc}")
                logger.error(
                    "download failed",
                    extra={
                        "event": "download_failed",
                        "video_id": video_id,
                        "error_class": exc.error_class,
                        "retryable": exc.retryable,
                    },
                )
                if auto_paused:
                    from vibarr import notify

                    logger.warning(
                        "queue paused after a bot check",
                        extra={
                            "event": "queue_paused",
                            "video_id": video_id,
                            "reason": "bot_check",
                        },
                    )
                    notify.queue_paused_by_bot_check(settings, conn)
                return DownloadOutcome(
                    video_id=video_id,
                    outcome="failed",
                    error_class=exc.error_class,
                    message=str(exc),
                )
            except Exception as exc:  # noqa: BLE001 - record every failure on the job row
                record_failure(conn, video_id, None, f"{type(exc).__name__}: {exc}")
                worker.fail_job(conn, job_id, f"{type(exc).__name__}: {exc}")
                logger.exception(
                    "download crashed",
                    extra={"event": "download_failed", "video_id": video_id},
                )
                return DownloadOutcome(
                    video_id=video_id,
                    outcome="failed",
                    message=f"{type(exc).__name__}: {exc}",
                )
            worker.complete_job(conn, job_id)
            conn.commit()
            return outcome
    finally:
        conn.close()


def sweep(
    settings: Settings,
    conn: sqlite3.Connection,
    *,
    artist_ids: Sequence[int] | None = None,
    limit: int | None = None,
    adapter: YtDlpAdapter | None = None,
    ffmpeg_runner: Runner | None = None,
    imvdb_adapter: DirectorSource | None = None,
    clock: Callable[[], datetime] | None = None,
) -> SweepReport:
    """Run the download queue to exhaustion, honouring pause, quiet hours and the rate cap.

    The claim batch is the exact remainder from :func:`download_claim_budget` (completed
    downloads in the rolling hour plus download jobs in flight are counted before claiming).
    """
    storage.cleanup_partial_files(settings, conn)
    reset_interrupted(conn)

    candidates = downloadable_videos(conn, artist_ids=artist_ids, limit=limit)
    already = 0 if limit is not None else placed_count(conn, artist_ids=artist_ids)
    archived = 0
    to_fetch: list[VideoRecord] = []
    for video in candidates:
        if video.path and Path(video.path).is_file():
            already += 1
            continue
        if (
            archive_contains(settings.archive_path, video.video_id)
            and not (settings.staging_dir / video.video_id).exists()
        ):
            archived += 1
            continue
        to_fetch.append(video)

    enqueue_download_jobs(conn, to_fetch)
    adapter = adapter or YtDlpAdapter(settings)
    queue: deque[str] = deque(video.video_id for video in to_fetch)
    counts: Counter[str] = Counter()
    failures: Counter[str] = Counter()
    failed_artists: dict[int, str] = {}
    touched_artists: set[int] = set()
    artist_by_video = {video.video_id: video.artist_id for video in to_fetch}
    paused_flag = quiet = rate_limited = False

    while queue:
        moment = clock() if clock else None
        if paused(conn):
            paused_flag = True
            break
        if within_quiet_hours(settings, moment):
            quiet = True
            break
        budget = download_claim_budget(settings, conn, moment)
        if budget.allowed <= 0:
            rate_limited = budget_exhausted(budget)
            break
        batch: list[tuple[int, str]] = _claimed_download_jobs(conn, budget.allowed)
        if not batch:
            break
        with ThreadPoolExecutor(max_workers=settings.concurrency) as pool:
            futures = [
                pool.submit(
                    _run_claimed_job,
                    settings,
                    job_id,
                    video_id,
                    adapter=adapter,
                    ffmpeg_runner=ffmpeg_runner,
                    imvdb_adapter=imvdb_adapter,
                )
                for job_id, video_id in batch
            ]
            for future in futures:
                outcome = future.result()
                counts[outcome.outcome] += 1
                artist_id = artist_by_video.get(outcome.video_id)
                if outcome.outcome == "failed":
                    error_class = outcome.error_class or "unknown"
                    failures[error_class] += 1
                    if artist_id is not None and artist_id not in failed_artists:
                        failed_artists[artist_id] = error_class
                elif outcome.outcome in {"new", "changed"} and artist_id is not None:
                    touched_artists.add(artist_id)
                if outcome.video_id in queue:
                    queue.remove(outcome.video_id)

    report = SweepReport(
        new=counts["new"],
        changed=counts["changed"],
        already=already + counts["already"],
        archived=archived + counts["archived"],
        failed=failures,
        failed_artists=failed_artists,
        paused=paused_flag,
        quiet_hours=quiet,
        rate_limited=rate_limited,
        queued=len(queue),
    )
    logger.info("sweep finished", extra={"event": "sweep_finished", **report.as_dict()})
    after_batch(settings, conn, report, sorted(touched_artists))
    return report


def after_batch(
    settings: Settings,
    conn: sqlite3.Connection,
    report: SweepReport,
    touched_artist_ids: Sequence[int],
) -> None:
    """Plex refresh + notifications for one finished batch (plan §M4.1–§M4.2).

    Both are no-ops when unconfigured, and neither may ever fail the batch: the refresh
    records its own failures as events, and a notification is best-effort.
    """
    from vibarr import notify, plex_refresh

    if report.new or report.changed:
        plex_refresh.refresh_after_batch(settings, conn, touched_artist_ids)
    notify.after_sweep(
        settings,
        conn,
        notify.SweepFacts(
            new=report.new,
            changed=report.changed,
            failed=dict(report.failed),
            failed_artists=dict(report.failed_artists),
            paused=report.paused,
            rate_limited=report.rate_limited,
        ),
    )


def placed_count(conn: sqlite3.Connection, *, artist_ids: Sequence[int] | None = None) -> int:
    """Approved videos whose recorded path still exists on disk (the *already* count)."""
    sql = (
        "SELECT v.path FROM video v JOIN artist a ON a.id = v.artist_id "
        "WHERE v.decision IN ('auto', 'approved') AND v.path IS NOT NULL"
    )
    parameters: list[object] = []
    if artist_ids:
        placeholders = ", ".join("?" for _ in artist_ids)
        sql += f" AND v.artist_id IN ({placeholders})"
        parameters.extend(int(artist_id) for artist_id in artist_ids)
    rows = conn.execute(sql, tuple(parameters)).fetchall()
    return sum(1 for row in rows if Path(str(row["path"])).is_file())


def reset_interrupted(conn: sqlite3.Connection) -> int:
    """Move videos left ``downloading`` by a dead process back to ``discovered``.

    A video whose download job is ``running`` is left alone: a CLI sweep must not reset the
    rows of a live service.
    """
    cursor = conn.execute(
        "UPDATE video SET status = 'discovered', updated_at = ? WHERE status = 'downloading' "
        "AND NOT EXISTS (SELECT 1 FROM job WHERE job.type = 'download' "
        "AND job.state = 'running' "
        "AND job.payload_json LIKE '%\"video_id\": \"' || video.video_id || '\"%')",
        (now_iso(),),
    )
    conn.commit()
    return cursor.rowcount


# --------------------------------------------------------------------------- service pool


class DownloadPool(threading.Thread):
    """Background thread that claims ``download`` jobs and runs ``concurrency`` at a time.

    Pacing (global pause, quiet hours, rolling hourly cap) is checked before every claim, so
    the queue drains at the configured rate.  The hourly cap is a hard cap: before claiming,
    the pool counts completed downloads in the rolling hour plus download jobs in flight and
    claims at most ``min(concurrency - in_flight, max_downloads_per_hour -
    completed_last_hour - in_flight)``; when no budget or no slot is free it waits on the
    poll interval, leaves the remainder ``queued`` (never failing them) and resumes as the
    rolling window frees budget, logging ``download_budget_spent`` while it waits.
    :meth:`stop` stops claiming immediately, waits up to ``VIBARR_DRAIN_TIMEOUT_S`` for
    in-flight subprocesses and only then terminates them — a terminated download leaves its
    ``.part`` in staging and resumes on the next run.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        poll_interval_s: float = worker.POLL_INTERVAL_S,
        adapter: YtDlpAdapter | None = None,
        ffmpeg_runner: Runner | None = None,
        clock: Callable[[], datetime] | None = None,
        current: Callable[[], Settings] | None = None,
    ) -> None:
        super().__init__(name="vibarr-downloads", daemon=True)
        self._settings = settings
        #: The settings in force now; ``settings`` only supplies what cannot change at run time.
        self._current = current if current is not None else (lambda: settings)
        self._poll_interval_s = poll_interval_s
        self._adapter = adapter
        self._ffmpeg_runner = ffmpeg_runner
        self._clock = clock
        self._stop_event = threading.Event()
        # Threads start only when used; the claim limit enforces ``concurrency``.
        self._executor = ThreadPoolExecutor(
            max_workers=MAX_CONCURRENCY, thread_name_prefix="vibarr-dl"
        )
        self._futures: set[Future[DownloadOutcome]] = set()
        self._lock = threading.Lock()
        self._budget_wait_logged_at: float | None = None

    def run(self) -> None:
        """Claim and run download jobs until :meth:`stop` is called."""
        adapter = self._adapter or YtDlpAdapter(self._settings)
        conn = db.connect(self._settings.db_path)
        try:
            while not self._stop_event.is_set():
                settings = self._current()
                moment = self._clock() if self._clock is not None else None
                if paused(conn) or within_quiet_hours(settings, moment):
                    self._stop_event.wait(self._poll_interval_s)
                    continue
                if self._pending() >= settings.concurrency:
                    self._stop_event.wait(self._poll_interval_s)
                    continue
                budget = download_claim_budget(settings, conn, moment)
                if budget.allowed <= 0:
                    if budget_exhausted(budget):
                        self._log_budget_spent(budget)
                    self._stop_event.wait(self._poll_interval_s)
                    continue
                limit = min(budget.allowed, settings.concurrency - self._pending())
                if limit <= 0:
                    self._stop_event.wait(self._poll_interval_s)
                    continue
                # A job may have paused the queue since the top of the loop.
                if paused(conn):
                    continue
                self._budget_wait_logged_at = None
                try:
                    batch = _claimed_download_jobs(conn, limit)
                except sqlite3.Error:
                    logger.exception(
                        "download pool could not claim jobs", extra={"event": "pool_error"}
                    )
                    self._stop_event.wait(self._poll_interval_s)
                    continue
                if not batch:
                    self._stop_event.wait(self._poll_interval_s)
                    continue
                # Read again: a change saved before these jobs were claimed applies to them.
                settings = self._current()
                for job_id, video_id in batch:
                    future = self._executor.submit(
                        _run_claimed_job,
                        settings,
                        job_id,
                        video_id,
                        adapter=adapter,
                        ffmpeg_runner=self._ffmpeg_runner,
                        imvdb_adapter=None,
                    )
                    with self._lock:
                        self._futures.add(future)
                    future.add_done_callback(self._discard)
        finally:
            conn.close()

    def _log_budget_spent(self, budget: ClaimBudget) -> None:
        """Log (at most once per ``BUDGET_LOG_INTERVAL_S``) that the hourly budget is spent."""
        now = time.monotonic()
        if (
            self._budget_wait_logged_at is not None
            and now - self._budget_wait_logged_at < BUDGET_LOG_INTERVAL_S
        ):
            return
        self._budget_wait_logged_at = now
        logger.info(
            "hourly download budget spent; leaving queued download jobs for the rolling window",
            extra={
                "event": "download_budget_spent",
                "completed_last_hour": budget.completed_last_hour,
                "in_flight": budget.in_flight,
                "max_downloads_per_hour": budget.max_per_hour,
                "concurrency": budget.concurrency,
                "poll_interval_s": self._poll_interval_s,
            },
        )

    def _discard(self, future: Future[DownloadOutcome]) -> None:
        with self._lock:
            self._futures.discard(future)
        try:
            outcome = future.result()
        except Exception:  # noqa: BLE001 - the job row already recorded the failure
            return
        if outcome.outcome in {"new", "changed"}:
            self._request_plex_refresh()

    def _request_plex_refresh(self) -> None:
        """Ask the worker for one debounced refresh pass after a successful placement."""
        from vibarr import plex_refresh

        if not plex_refresh.enabled(self._settings):
            return
        try:
            conn = db.connect(self._settings.db_path)
        except sqlite3.Error:
            logger.exception("could not queue a plex refresh", extra={"event": "pool_error"})
            return
        try:
            worker.enqueue_if_absent(conn, "plex_refresh")
        except sqlite3.Error:
            logger.exception("could not queue a plex refresh", extra={"event": "pool_error"})
        finally:
            conn.close()

    def _pending(self) -> int:
        with self._lock:
            return sum(1 for future in self._futures if not future.done())

    def stop(self) -> None:
        """Stop claiming, drain in-flight downloads, then terminate what is left."""
        from vibarr.adapters.ytdlp import terminate_all

        self._stop_event.set()
        deadline = time.monotonic() + self._settings.drain_timeout_s
        while time.monotonic() < deadline and self._pending():
            time.sleep(0.2)
        if self._pending():
            logger.warning(
                "drain timeout reached; terminating in-flight downloads",
                extra={"event": "download_drain_timeout", "pending": self._pending()},
            )
            terminate_all()
        self._executor.shutdown(wait=True, cancel_futures=False)
        if self.is_alive():
            self.join(timeout=10)
