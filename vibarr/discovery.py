"""Candidate discovery: catalogue-shaped sources first, score-gated last resort (plan §M2.2).

One ``discover`` job per artist:

1. **YouTube Music** (primary) — ``MUSIC_VIDEO_TYPE_OMV`` rows for each trusted channel;
2. **IMVDb** (secondary, default off) — entity videos joined with their primary YouTube id;
3. **Channel enumeration** (tertiary) — ``yt-dlp --flat-playlist`` over the channel's Videos
   tab, or the channel's official "… Videos" playlist when it has no Videos tab;
4. **Search** (last resort) — ``ytsearch5:<artist> <title> official`` for at most three
   tracks that still have no candidate.  Search-sourced rows are *always* forced to review.

Every source is dependencies-injected, bounded and failure-isolated: one broken source logs
and the artist continues.  Candidates are de-duplicated on ``(artist_id, video_id)``, the
artist's whole batch is assembled **before** scoring so the view median is computed once,
and every row is stored with its full ``signals_json``; rejected rows are logged with their
score and an ``event`` row.  Nothing here downloads or writes to the music share.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast

from vibarr import content, naming, scoring, track_rule
from vibarr.adapters import oembed
from vibarr.adapters.base import AdapterError, as_int
from vibarr.adapters.imvdb import ImvdbAdapter, entity_id_map
from vibarr.adapters.oembed import TitleProber
from vibarr.adapters.ytmusic import YtMusicAdapter
from vibarr.channels import YtDlpChannelProbe
from vibarr.matching import (
    TrackCandidate,
    TrackMatch,
    best_title_match,
    display_song_title,
    match_track,
    norm,
)
from vibarr.models import CandidateSource, ChannelRole, ContentType
from vibarr.scoring import TRUSTED_ROLES, ScoreResult, ScoreWeights

if TYPE_CHECKING:
    from vibarr.config import Settings

logger = logging.getLogger("vibarr.discovery")

#: yt-dlp ``--print`` template mandated by plan §M2.2 (``|``-separated, views captured).
PRINT_TEMPLATE = "%(id)s|%(title)s|%(view_count)s|%(duration)s"

#: Source preference order — lower wins when two sources produce the same video id.
SOURCE_ORDER: tuple[CandidateSource, ...] = ("ytmusic_omv", "imvdb", "channel_enum", "search")

#: Cap on search queries per artist (plan §M2.2: ≤ 3 queries).
MAX_SEARCH_QUERIES = 3

#: Video statuses a re-discovery must never overwrite: the row already holds a download outcome
#: (or, from v0.4.0, a terminal failure / an operator's ignore).  The candidate row is still
#: written; only the video row's status and decision are left alone.
PRESERVED_STATUSES: Final[frozenset[str]] = frozenset(
    {"queued", "downloading", "downloaded", "unlinked", "failed", "ignored"}
)

#: Results taken per search query.
SEARCH_RESULT_LIMIT = 5

#: Playlist titles that are explicitly *not* a music-video playlist.
_NON_VIDEO_PLAYLIST_WORDS = ("lyric", "live", "shorts", "podcast", "interview")


@dataclass(frozen=True, slots=True)
class EnumeratedVideo:
    """One row printed by yt-dlp's flat-playlist enumeration."""

    video_id: str
    title: str
    views: int | None
    duration_s: int | None


def parse_enumerated(output: str) -> tuple[EnumeratedVideo, ...]:
    """Parse ``id|title|view_count|duration`` lines; unparseable lines are skipped."""
    rows: list[EnumeratedVideo] = []
    for line in output.splitlines():
        parts = line.split("|")
        if len(parts) < 4:
            continue
        video_id = parts[0].strip()
        title = "|".join(parts[1:-2]).strip()
        views = as_int(parts[-2].strip()) if parts[-2].strip().isdigit() else None
        duration = as_int(parts[-1].strip()) if parts[-1].strip().isdigit() else None
        if not video_id or not title:
            continue
        rows.append(
            EnumeratedVideo(video_id=video_id, title=title, views=views, duration_s=duration)
        )
    return tuple(rows)


def _subprocess_runner(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
    """The same subprocess contract the channel probe uses (timeout → non-zero rc)."""
    import subprocess

    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 1, "", f"timeout after {timeout_s:.0f}s"
    except (OSError, subprocess.SubprocessError):
        return 1, "", "subprocess failed"
    return completed.returncode, completed.stdout, completed.stderr


class ChannelEnumerator(YtDlpChannelProbe):
    """yt-dlp enumeration reusing the channel probe's timeout/retry/bot-wall guards.

    The parent class owns the subprocess contract (hard timeout, at most ``attempts`` tries,
    fail-fast on a bot wall, disable after repeated failures).  This subclass only adds the
    output templates discovery needs, plus one deliberate relaxation: a channel that simply
    *has no* Videos/Playlists tab is an expected answer, not a failure, so it must not count
    towards the disable-after-N-failures guard.
    """

    def __init__(
        self,
        binary: Path | None,
        *,
        timeout_s: float = 20.0,
        attempts: int = 2,
        max_consecutive_failures: int = 3,
        runner: Callable[[list[str], float], tuple[int, str, str]] | None = None,
    ) -> None:
        self._last_stderr = ""
        base_runner = runner if runner is not None else _subprocess_runner

        def capturing(argv: list[str], timeout: float) -> tuple[int, str, str]:
            code, stdout, stderr = base_runner(argv, timeout)
            self._last_stderr = stderr
            return code, stdout, stderr

        super().__init__(
            binary,
            timeout_s=timeout_s,
            attempts=attempts,
            max_consecutive_failures=max_consecutive_failures,
            runner=capturing,
        )

    def videos_tab(self, channel_id: str, limit: int) -> tuple[EnumeratedVideo, ...]:
        """Enumerate ``https://www.youtube.com/channel/<id>/videos``."""
        output, _completed = self._run_tab(
            [
                "--flat-playlist",
                "--playlist-end",
                str(max(1, limit)),
                "--print",
                PRINT_TEMPLATE,
                f"https://www.youtube.com/channel/{channel_id}/videos",
            ]
        )
        return parse_enumerated(output) if output else ()

    def playlist_rows(self, channel_id: str) -> tuple[tuple[str, str], ...]:
        """``(playlist_id, title)`` pairs from the channel's Playlists tab."""
        output, _completed = self._run_tab(
            [
                "--flat-playlist",
                "--print",
                "%(id)s|%(title)s",
                f"https://www.youtube.com/channel/{channel_id}/playlists",
            ]
        )
        if not output:
            return ()
        rows: list[tuple[str, str]] = []
        for line in output.splitlines():
            playlist_id, _, title = line.partition("|")
            if playlist_id.strip() and title.strip():
                rows.append((playlist_id.strip(), title.strip()))
        return tuple(rows)

    def preferred_video_playlist(self, channel_id: str) -> str | None:
        """The channel's official music-video playlist, if it has an obvious one."""
        best: tuple[int, int, str] | None = None
        for playlist_id, title in self.playlist_rows(channel_id):
            normalised = norm(title)
            if not normalised or any(word in normalised for word in _NON_VIDEO_PLAYLIST_WORDS):
                continue
            if "video" not in normalised:
                continue
            rank = 2 if "music video" in normalised else 1
            candidate = (rank, len(normalised), playlist_id)
            if best is None or (-candidate[0], candidate[1], candidate[2]) < (
                -best[0],
                best[1],
                best[2],
            ):
                best = candidate
        return best[2] if best is not None else None

    def playlist_videos(self, playlist_id: str, limit: int) -> tuple[EnumeratedVideo, ...]:
        """Enumerate a playlist by id (same output template as the Videos tab)."""
        output, _completed = self._run_tab(
            [
                "--flat-playlist",
                "--playlist-end",
                str(max(1, limit)),
                "--print",
                PRINT_TEMPLATE,
                f"https://www.youtube.com/playlist?list={playlist_id}",
            ]
        )
        return parse_enumerated(output) if output else ()

    def channel_videos(self, channel_id: str, limit: int) -> tuple[EnumeratedVideo, ...]:
        """Videos tab first, then the channel's official music-video playlist."""
        videos = self.videos_tab(channel_id, limit)
        if videos:
            return videos
        playlist_id = self.preferred_video_playlist(channel_id)
        if playlist_id is None:
            return ()
        logger.info(
            "channel has no videos tab; using its video playlist",
            extra={"event": "channel_playlist_fallback", "channel_id": channel_id},
        )
        return self.playlist_videos(playlist_id, limit)

    def search_videos(
        self, query: str, limit: int = SEARCH_RESULT_LIMIT
    ) -> tuple[EnumeratedVideo, ...]:
        """Free-text search — the last resort, always reviewed before download."""
        output, _completed = self._run_tab(
            [
                "--flat-playlist",
                "--print",
                PRINT_TEMPLATE,
                f"ytsearch{max(1, limit)}:{query}",
            ]
        )
        return parse_enumerated(output) if output else ()

    def _run_tab(self, arguments: list[str]) -> tuple[str | None, bool]:
        """``_run`` without counting an expected "no such tab" answer as a failure.

        Every other failure keeps the parent's disable-after-N guard intact: only the
        "This channel does not have a videos/playlists tab" answer is a real, non-transient
        result and resets the counter.
        """
        output, completed = self._run(arguments)
        if output is None and not self.blocked and "does not have a" in self._last_stderr.lower():
            self._consecutive_failures = 0
        return output, completed


@dataclass(frozen=True, slots=True)
class DiscoverySources:
    """The injectable source set; any member may be ``None`` (that source is absent)."""

    ytmusic: YtMusicAdapter | None = None
    imvdb: ImvdbAdapter | None = None
    enumerator: ChannelEnumerator | None = None
    imvdb_entities: Mapping[str, int] = field(default_factory=dict)
    prober: TitleProber | None = None

    def entity_for(self, mbid: str | None) -> int | None:
        """IMVDb entity id for an artist MBID, if the operator supplied one."""
        if not mbid or not self.imvdb_entities:
            return None
        return self.imvdb_entities.get(mbid)


def build_sources(
    settings: Settings,
    *,
    ytmusic: YtMusicAdapter | None = None,
    imvdb: ImvdbAdapter | None = None,
    enumerator: ChannelEnumerator | None = None,
) -> DiscoverySources:
    """Build the live source set (tests inject their own)."""
    if imvdb is None and settings.imvdb_enabled and settings.imvdb_key:
        from vibarr.adapters.base import HttpJsonTransport

        imvdb = ImvdbAdapter(HttpJsonTransport(timeout_s=30.0), settings.imvdb_key)
    entities: dict[str, int] = {}
    if settings.imvdb_entity_csv is not None:
        entities = entity_id_map(settings.imvdb_entity_csv)
    return DiscoverySources(
        ytmusic=ytmusic if ytmusic is not None else YtMusicAdapter.live(),
        imvdb=imvdb,
        enumerator=(
            enumerator
            if enumerator is not None
            else ChannelEnumerator(settings.ytdlp_resolved, timeout_s=60.0)
        ),
        imvdb_entities=entities,
        prober=oembed.build_prober(settings) if settings.probe_titles else None,
    )


@dataclass(frozen=True, slots=True)
class RawCandidate:
    """One video as a source reported it, before scoring and persistence."""

    video_id: str
    title: str
    source: CandidateSource
    channel_id: str | None = None
    channel_role: ChannelRole | None = None
    channel_approved: bool = True
    duration_s: int | None = None
    published_year: int | None = None
    views: int | None = None
    album: str | None = None
    year: int | None = None
    thumb_url: str | None = None
    imvdb_match: bool = False


@dataclass(frozen=True, slots=True)
class ArtistDiscoveryReport:
    """Per-artist discovery counters."""

    artist_id: int
    artist_name: str = ""
    ytmusic_rows: int = 0
    imvdb_rows: int = 0
    channel_rows: int = 0
    search_rows: int = 0
    merged: int = 0
    auto: int = 0
    pending: int = 0
    rejected: int = 0
    linked: int = 0
    unlinked: int = 0
    unchanged: int = 0
    errors: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        """JSON-ready counters."""
        return {
            "artist_id": self.artist_id,
            "artist": self.artist_name,
            "ytmusic_rows": self.ytmusic_rows,
            "imvdb_rows": self.imvdb_rows,
            "channel_rows": self.channel_rows,
            "search_rows": self.search_rows,
            "merged": self.merged,
            "auto": self.auto,
            "pending": self.pending,
            "rejected": self.rejected,
            "linked": self.linked,
            "unlinked": self.unlinked,
            "unchanged": self.unchanged,
            "errors": list(self.errors),
        }


@dataclass(frozen=True, slots=True)
class DiscoveryReport:
    """Aggregate counters for a discovery run."""

    artists: tuple[ArtistDiscoveryReport, ...] = ()

    def as_dict(self) -> dict[str, object]:
        """JSON-ready totals plus the per-artist rows."""
        totals = {
            "artists": len(self.artists),
            "ytmusic_rows": sum(item.ytmusic_rows for item in self.artists),
            "imvdb_rows": sum(item.imvdb_rows for item in self.artists),
            "channel_rows": sum(item.channel_rows for item in self.artists),
            "search_rows": sum(item.search_rows for item in self.artists),
            "merged": sum(item.merged for item in self.artists),
            "auto": sum(item.auto for item in self.artists),
            "pending": sum(item.pending for item in self.artists),
            "rejected": sum(item.rejected for item in self.artists),
            "linked": sum(item.linked for item in self.artists),
            "unlinked": sum(item.unlinked for item in self.artists),
            "unchanged": sum(item.unchanged for item in self.artists),
            "errors": sum(len(item.errors) for item in self.artists),
        }
        return {**totals, "per_artist": [item.as_dict() for item in self.artists]}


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
    payload: Mapping[str, object],
) -> None:
    conn.execute(
        "INSERT INTO event (ts, kind, artist_id, video_id, job_id, payload_json) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            _now(),
            kind,
            artist_id,
            video_id,
            _job_id(),
            json.dumps(dict(payload), ensure_ascii=False),
        ),
    )


def _track_candidates(conn: sqlite3.Connection, artist_id: int) -> tuple[TrackCandidate, ...]:
    rows = conn.execute(
        "SELECT id, title, title_variants, album_title, album_year, duration_ms "
        "FROM track_ref WHERE artist_id = ? ORDER BY id",
        (artist_id,),
    ).fetchall()
    candidates: list[TrackCandidate] = []
    for row in rows:
        raw_variants = row["title_variants"]
        variants: tuple[str, ...] = ()
        if isinstance(raw_variants, str) and raw_variants:
            try:
                decoded = json.loads(raw_variants)
            except ValueError:
                decoded = []
            if isinstance(decoded, list):
                variants = tuple(str(item) for item in decoded)
        duration_ms = as_int(row["duration_ms"])
        candidates.append(
            TrackCandidate(
                track_ref_id=int(row["id"]),
                title=str(row["title"]),
                album_title=str(row["album_title"]) if row["album_title"] is not None else None,
                album_year=as_int(row["album_year"]),
                duration_s=(duration_ms / 1000.0) if duration_ms is not None else None,
                title_variants=variants,
            )
        )
    return tuple(candidates)


@dataclass(frozen=True, slots=True)
class _ChannelRow:
    channel_id: str
    role: ChannelRole
    approved: bool


def _channels(conn: sqlite3.Connection, artist_id: int) -> tuple[_ChannelRow, ...]:
    rows = conn.execute(
        "SELECT channel_id, role, approved_by FROM artist_channel WHERE artist_id = ? ORDER BY id",
        (artist_id,),
    ).fetchall()
    seen: set[str] = set()
    channels: list[_ChannelRow] = []
    for row in rows:
        channel_id = str(row["channel_id"])
        if channel_id in seen:
            continue
        seen.add(channel_id)
        channels.append(
            _ChannelRow(
                channel_id=channel_id,
                role=cast("ChannelRole", str(row["role"])),
                approved=row["approved_by"] is not None,
            )
        )
    return tuple(channels)


def _discoverable(channel: _ChannelRow) -> bool:
    """Topic channels are audio-only; everything else in a trusted role is browsable."""
    if channel.role == "topic":
        return False
    return channel.role in TRUSTED_ROLES or channel.approved


def _merge(existing: RawCandidate, incoming: RawCandidate) -> RawCandidate:
    """Merge two observations of one video id, keeping the higher-preference source."""
    ranks = {source: index for index, source in enumerate(SOURCE_ORDER)}
    if ranks[incoming.source] < ranks[existing.source]:
        base, extra = incoming, existing
    else:
        base, extra = existing, incoming
    return replace(
        base,
        views=base.views if base.views is not None else extra.views,
        duration_s=base.duration_s if base.duration_s is not None else extra.duration_s,
        published_year=(
            base.published_year if base.published_year is not None else extra.published_year
        ),
        album=base.album if base.album is not None else extra.album,
        year=base.year if base.year is not None else extra.year,
        thumb_url=base.thumb_url if base.thumb_url is not None else extra.thumb_url,
        channel_id=base.channel_id if base.channel_id is not None else extra.channel_id,
        channel_role=base.channel_role if base.channel_role is not None else extra.channel_role,
        imvdb_match=base.imvdb_match or extra.imvdb_match,
    )


def _collect(
    artist_mbid: str | None,
    channels: Sequence[_ChannelRow],
    sources: DiscoverySources,
    backfill_depth: int,
    errors: list[str],
) -> tuple[list[RawCandidate], dict[str, int]]:
    """Gather ytmusic / IMVDb / channel-enum candidates; never raises."""
    collected: dict[str, RawCandidate] = {}
    counts = {"ytmusic_rows": 0, "imvdb_rows": 0, "channel_rows": 0, "merged": 0}

    def add(candidate: RawCandidate) -> None:
        existing = collected.get(candidate.video_id)
        if existing is None:
            collected[candidate.video_id] = candidate
            return
        merged = _merge(existing, candidate)
        counts["merged"] += 1
        collected[candidate.video_id] = merged

    for channel in channels:
        if not _discoverable(channel):
            continue
        if sources.ytmusic is not None:
            try:
                yt_rows = sources.ytmusic.artist_videos(channel.channel_id)
            except AdapterError as exc:
                errors.append(f"ytmusic {channel.channel_id}: {exc.error_class}")
                logger.warning(
                    "ytmusic discovery failed",
                    extra={
                        "event": "discovery_source_failed",
                        "source": "ytmusic_omv",
                        "channel_id": channel.channel_id,
                        "error_class": exc.error_class,
                    },
                )
                yt_rows = ()
            for yt_video in yt_rows:
                counts["ytmusic_rows"] += 1
                add(
                    RawCandidate(
                        video_id=yt_video.video_id,
                        title=yt_video.title,
                        source="ytmusic_omv",
                        channel_id=channel.channel_id,
                        channel_role=channel.role,
                        channel_approved=channel.approved,
                        duration_s=yt_video.duration_s,
                        views=yt_video.views,
                        album=yt_video.album,
                        year=yt_video.year,
                        thumb_url=yt_video.thumb_url,
                    )
                )
        if sources.enumerator is not None:
            try:
                enum_rows = sources.enumerator.channel_videos(channel.channel_id, backfill_depth)
            except AdapterError as exc:  # pragma: no cover - _run swallows failures
                errors.append(f"channel_enum {channel.channel_id}: {exc.error_class}")
                enum_rows = ()
            for enum_video in enum_rows:
                counts["channel_rows"] += 1
                add(
                    RawCandidate(
                        video_id=enum_video.video_id,
                        title=enum_video.title,
                        source="channel_enum",
                        channel_id=channel.channel_id,
                        channel_role=channel.role,
                        channel_approved=channel.approved,
                        duration_s=enum_video.duration_s,
                        views=enum_video.views,
                    )
                )

    entity_id = sources.entity_for(artist_mbid)
    if sources.imvdb is not None and entity_id is not None:
        try:
            entity_videos = sources.imvdb.artist_videos(entity_id)
        except AdapterError as exc:
            errors.append(f"imvdb {entity_id}: {exc.error_class}")
            logger.warning(
                "imvdb discovery failed",
                extra={
                    "event": "discovery_source_failed",
                    "source": "imvdb",
                    "error_class": exc.error_class,
                },
            )
            entity_videos = ()
        for entity_video in entity_videos:
            if entity_video.youtube_id is None:
                continue
            counts["imvdb_rows"] += 1
            add(
                RawCandidate(
                    video_id=entity_video.youtube_id,
                    title=(f"{', '.join(entity_video.artists)} - {entity_video.song_title}").strip(
                        " -"
                    ),
                    source="imvdb",
                    published_year=entity_video.year,
                    year=entity_video.year,
                    imvdb_match=True,
                )
            )
    return list(collected.values()), counts


def match_candidate(
    candidate: RawCandidate,
    tracks: Sequence[TrackCandidate],
    artist_name: str,
    settings: Settings,
) -> tuple[TrackMatch, TrackCandidate | None]:
    match = match_track(
        video_title=candidate.title,
        video_duration_s=candidate.duration_s,
        candidates=tracks,
        artist_name=artist_name,
        album_title=candidate.album,
        year=candidate.year,
        tolerance_s=settings.duration_tolerance_s,
    )
    if match.track_ref_id is None:
        # Title-matched but not linkable (duration gate or low confidence): the scoring
        # engine still needs that track so rule 4's hard reject can fire.
        return match, best_title_match(
            video_title=candidate.title,
            candidates=tracks,
            artist_name=artist_name,
        )
    for track in tracks:
        if track.track_ref_id == match.track_ref_id:
            return match, track
    return match, None


def candidate_inputs(
    candidate: RawCandidate, track: TrackCandidate | None
) -> scoring.CandidateInputs:
    return scoring.CandidateInputs(
        title=candidate.title,
        source=candidate.source,
        channel_role=candidate.channel_role,
        duration_s=candidate.duration_s,
        track_duration_s=int(track.duration_s) if track is not None and track.duration_s else None,
        album_year=track.album_year if track is not None else candidate.year,
        published_year=candidate.published_year,
        views=candidate.views,
        imvdb_match=candidate.imvdb_match,
        force_pending=candidate.source == "search"
        or (candidate.channel_role == "inferred" and not candidate.channel_approved),
    )


def _screen_candidate(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    candidate: RawCandidate,
    result: ScoreResult,
    artist_content_types: str | None,
    prober: TitleProber | None,
) -> tuple[content.Classification, content.PolicyOutcome, str | None, str | None]:
    """Probe a would-be-auto candidate once, classify it and apply owner decision A.

    Only ``result.decision == "auto"`` rows are probed during discovery (a ``force_pending``
    row is already ``pending``, so it is never probed here).  ``probed_at`` records the
    attempt (success or failure); ``probed_title`` only a success.  With no probe title the
    stored title decides under the same rule.
    """
    row = conn.execute(
        "SELECT content_type, probed_title, probed_at FROM video WHERE video_id = ?",
        (candidate.video_id,),
    ).fetchone()
    current_raw = (
        str(row["content_type"]) if row is not None and row["content_type"] is not None else ""
    )
    current_type: ContentType = (
        cast(ContentType, current_raw) if current_raw in naming.content_types() else "music_video"
    )
    probed_title = (
        str(row["probed_title"]) if row is not None and row["probed_title"] is not None else None
    )
    probed_at = str(row["probed_at"]) if row is not None and row["probed_at"] is not None else None
    if (
        result.decision == "auto"
        and settings.probe_titles
        and prober is not None
        and probed_at is None
    ):
        fetched = prober.probe_title(candidate.video_id)
        probed_at = _now()
        if fetched is not None:
            probed_title = fetched
    if probed_title is not None:
        classification = content.classify(probed_title, source="probe")
    else:
        classification = content.classify(candidate.title, source="title")
    policy = content.apply_policy(
        band=result.decision,
        content_class=classification.content_class,
        content_types_json=artist_content_types,
        current_content_type=current_type,
    )
    return classification, policy, probed_title, probed_at


def _decided_by_user(conn: sqlite3.Connection, video_id: str) -> bool:
    """True when a human approved, rejected or deleted this video under any artist."""
    row = conn.execute(
        "SELECT 1 FROM candidate WHERE video_id = ? AND decided_by = 'user' "
        # A deleted video may have no candidate row to carry the decision.
        "UNION ALL SELECT 1 FROM video WHERE video_id = ? AND error_class = ? LIMIT 1",
        (video_id, video_id, track_rule.OWNER_REASON),
    ).fetchone()
    return row is not None


def _persist(
    conn: sqlite3.Connection,
    *,
    artist_id: int,
    artist_name: str,
    candidate: RawCandidate,
    match: TrackMatch,
    track: TrackCandidate | None,
    result: ScoreResult,
    classification: content.Classification,
    policy: content.PolicyOutcome,
    probed_title: str | None = None,
    probed_at: str | None = None,
    require_match: bool = False,
    rule_rejected: bool = False,
) -> str:
    """Store the candidate + video rows; return ``inserted``/``updated``/``preserved``.

    The candidate row is written/updated unless a human decided it.  An existing video row is
    left alone when its status is in ``PRESERVED_STATUSES`` or when a human decided the video
    under any artist: the row is shared, so another artist's scan must not replace the
    decision or the owner.

    With ``require_match`` (the track-match rule) a relinked video is preserved too, and a
    ``rule_rejected`` row never replaces a human decision or another artist's video.
    """
    now = _now()
    signals_json = json.dumps(
        {**dict(result.signals), "content_class": classification.content_class},
        ensure_ascii=False,
    )
    evidence_json = classification.evidence_json()
    status = policy.decision
    song_title = (
        track.title if track is not None else display_song_title(candidate.title, artist_name)
    )

    existing = conn.execute(
        "SELECT id, status, decided_by, score FROM candidate WHERE artist_id = ? AND video_id = ?",
        (artist_id, candidate.video_id),
    ).fetchone()
    outcome = "inserted"
    if existing is None:
        conn.execute(
            "INSERT INTO candidate (artist_id, video_id, track_ref_id, title, song_title, album, "
            "year, duration_s, published_at, channel_id, channel_role, thumb_url, source, views, "
            "score, signals_json, status, decided_at, decided_by, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                artist_id,
                candidate.video_id,
                match.track_ref_id,
                candidate.title,
                song_title,
                candidate.album,
                candidate.year,
                candidate.duration_s,
                candidate.channel_id,
                candidate.channel_role,
                candidate.thumb_url,
                candidate.source,
                candidate.views,
                result.score,
                signals_json,
                status,
                now if status in {"auto", "rejected"} else None,
                "auto" if status in {"auto", "rejected"} else None,
                now,
                now,
            ),
        )
    elif str(existing["decided_by"]) == "user" or (
        require_match and track_rule.relinked(conn, candidate.video_id)
    ):
        # A human approved or rejected this row: a re-scan never overrides it.
        outcome = "preserved"
    elif str(existing["status"]) == status and int(existing["score"]) == result.score:
        outcome = "unchanged"
        conn.execute(
            "UPDATE candidate SET signals_json = ?, updated_at = ? WHERE id = ?",
            (signals_json, now, int(existing["id"])),
        )
        if require_match:
            # Later checks of the rule read these, so they hold the current values.
            conn.execute(
                "UPDATE candidate SET track_ref_id = ?, title = ?, duration_s = ?, album = ?, "
                "year = ? WHERE id = ?",
                (
                    match.track_ref_id,
                    candidate.title,
                    candidate.duration_s,
                    candidate.album,
                    candidate.year,
                    int(existing["id"]),
                ),
            )
    else:
        outcome = "updated"
        conn.execute(
            "UPDATE candidate SET track_ref_id = ?, title = ?, song_title = ?, album = ?, "
            "year = ?, duration_s = ?, channel_id = ?, channel_role = ?, thumb_url = ?, "
            "source = ?, views = ?, score = ?, signals_json = ?, status = ?, decided_at = ?, "
            "decided_by = ?, updated_at = ? WHERE id = ?",
            (
                match.track_ref_id,
                candidate.title,
                song_title,
                candidate.album,
                candidate.year,
                candidate.duration_s,
                candidate.channel_id,
                candidate.channel_role,
                candidate.thumb_url,
                candidate.source,
                candidate.views,
                result.score,
                signals_json,
                status,
                now if status in {"auto", "rejected"} else None,
                "auto" if status in {"auto", "rejected"} else None,
                now,
                int(existing["id"]),
            ),
        )

    if outcome == "preserved":
        # The human already decided this candidate: the video row keeps that decision.
        return outcome

    video_decision = policy.decision if policy.decision in {"auto", "rejected"} else None
    video_status = "rejected" if policy.decision == "rejected" else "discovered"
    video_existing = conn.execute(
        "SELECT status, artist_id FROM video WHERE video_id = ?", (candidate.video_id,)
    ).fetchone()
    if video_existing is not None and (
        str(video_existing["status"]) in PRESERVED_STATUSES
        or _decided_by_user(conn, candidate.video_id)
        or (
            require_match
            and (
                track_rule.relinked(conn, candidate.video_id)
                or (rule_rejected and track_rule.human_decided(conn, candidate.video_id))
            )
        )
        # A non-match under one artist must not reject a video another artist owns.
        or (rule_rejected and int(video_existing["artist_id"]) != artist_id)
    ):
        # One video row serves every artist: a human decision under any of them holds.
        return outcome
    if video_existing is None:
        conn.execute(
            "INSERT INTO video (video_id, artist_id, track_ref_id, match_confidence, "
            "version_note, content_type, title, song_title, album, year, duration_s, "
            "published_at, views, channel_id, thumb_url, status, score, signals_json, "
            "decision, content_class, content_class_source, content_class_evidence, "
            "probed_title, probed_at, created_at, updated_at, error_class, error_message) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?)",
            (
                candidate.video_id,
                artist_id,
                match.track_ref_id,
                match.confidence if match.track_ref_id is not None else None,
                match.version_note,
                policy.content_type,
                candidate.title,
                song_title,
                candidate.album,
                candidate.year,
                candidate.duration_s,
                candidate.views,
                candidate.channel_id,
                candidate.thumb_url,
                video_status,
                result.score,
                signals_json,
                video_decision,
                classification.content_class,
                classification.source,
                evidence_json,
                probed_title,
                probed_at,
                now,
                now,
                track_rule.REASON if rule_rejected else None,
                track_rule.MESSAGE if rule_rejected else None,
            ),
        )
    else:
        conn.execute(
            "UPDATE video SET artist_id = ?, track_ref_id = ?, match_confidence = ?, "
            "version_note = ?, title = ?, song_title = ?, album = ?, year = ?, duration_s = ?, "
            "views = COALESCE(?, views), channel_id = ?, thumb_url = ?, status = ?, score = ?, "
            "signals_json = ?, decision = ?, content_type = ?, content_class = ?, "
            "content_class_source = ?, content_class_evidence = ?, "
            "probed_title = COALESCE(?, probed_title), probed_at = COALESCE(?, probed_at), "
            "error_message = CASE WHEN ? THEN ? WHEN error_class = ? THEN NULL "
            "ELSE error_message END, "
            "error_class = CASE WHEN ? THEN ? WHEN error_class = ? THEN NULL "
            "ELSE error_class END, "
            "updated_at = ? WHERE video_id = ?",
            (
                artist_id,
                match.track_ref_id,
                match.confidence if match.track_ref_id is not None else None,
                match.version_note,
                candidate.title,
                song_title,
                candidate.album,
                candidate.year,
                candidate.duration_s,
                candidate.views,
                candidate.channel_id,
                candidate.thumb_url,
                video_status,
                result.score,
                signals_json,
                video_decision,
                policy.content_type,
                classification.content_class,
                classification.source,
                evidence_json,
                probed_title,
                probed_at,
                rule_rejected,
                track_rule.MESSAGE,
                track_rule.REASON,
                rule_rejected,
                track_rule.REASON,
                track_rule.REASON,
                now,
                candidate.video_id,
            ),
        )
    return outcome


@dataclass(frozen=True, slots=True)
class _Evaluated:
    """One candidate matched, scored, screened and stored."""

    match: TrackMatch
    result: ScoreResult
    classification: content.Classification
    policy: content.PolicyOutcome
    rule_rejected: bool
    outcome: str


def _evaluate(
    settings: Settings,
    conn: sqlite3.Connection,
    *,
    artist_id: int,
    artist_name: str,
    artist_content_types: str | None,
    candidate: RawCandidate,
    tracks: Sequence[TrackCandidate],
    weights: ScoreWeights,
    median: int | None,
    prober: TitleProber | None,
) -> _Evaluated:
    """Match, score, screen and store one candidate (discovery and re-evaluation)."""
    match, track = match_candidate(candidate, tracks, artist_name, settings)
    result = scoring.score(candidate_inputs(candidate, track), weights, median)
    rule_rejected = settings.require_track_match and not match.passed_gates
    if rule_rejected:
        # Score and signals stay as computed; only the band changes, so nothing is probed.
        result = replace(result, decision="rejected")
    classification, policy, probed_title, probed_at = _screen_candidate(
        conn,
        settings,
        candidate=candidate,
        result=result,
        artist_content_types=artist_content_types,
        prober=prober,
    )
    outcome = _persist(
        conn,
        artist_id=artist_id,
        artist_name=artist_name,
        candidate=candidate,
        match=match,
        track=track,
        result=result,
        classification=classification,
        policy=policy,
        probed_title=probed_title,
        probed_at=probed_at,
        require_match=settings.require_track_match,
        rule_rejected=rule_rejected,
    )
    return _Evaluated(match, result, classification, policy, rule_rejected, outcome)


def _signal(raw: object, rule: str, key: str) -> object:
    """One value from a stored ``signals_json``, or ``None``."""
    try:
        decoded = json.loads(str(raw))
    except ValueError:
        return None
    section = decoded.get(rule) if isinstance(decoded, dict) else None
    return section.get(key) if isinstance(section, dict) else None


def reevaluate_candidate(
    settings: Settings,
    conn: sqlite3.Connection,
    artist_id: int,
    video_id: str,
    *,
    prober: TitleProber | None = None,
) -> str | None:
    """Match, score, screen and store one known candidate again; its new decision, or ``None``."""
    artist = conn.execute(
        "SELECT name, content_types FROM artist WHERE id = ?", (artist_id,)
    ).fetchone()
    row = conn.execute(
        "SELECT * FROM candidate WHERE artist_id = ? AND video_id = ?", (artist_id, video_id)
    ).fetchone()
    if artist is None or row is None:
        return None
    role = cast("ChannelRole | None", row["channel_role"])
    source = cast("CandidateSource", str(row["source"]))
    approved = {item.channel_id: item.approved for item in _channels(conn, artist_id)}
    candidate = RawCandidate(
        video_id=video_id,
        title=str(row["title"]),
        source=source,
        channel_id=row["channel_id"],
        channel_role=role,
        channel_approved=approved.get(str(row["channel_id"]), role != "inferred"),
        duration_s=as_int(row["duration_s"]),
        published_year=as_int(_signal(row["signals_json"], "release_year", "published_year")),
        views=as_int(row["views"]),
        album=row["album"],
        year=as_int(row["year"]),
        thumb_url=row["thumb_url"],
        imvdb_match=source == "imvdb"
        or _signal(row["signals_json"], "source_match", "via") == "imvdb",
    )
    views = conn.execute("SELECT views FROM candidate WHERE artist_id = ?", (artist_id,)).fetchall()
    evaluated = _evaluate(
        settings,
        conn,
        artist_id=artist_id,
        artist_name=str(artist["name"]),
        artist_content_types=artist["content_types"],
        candidate=candidate,
        tracks=_track_candidates(conn, artist_id),
        weights=ScoreWeights.from_settings(settings),
        median=scoring.artist_median_views(as_int(item["views"]) for item in views),
        prober=prober,
    )
    return evaluated.policy.decision


def discover_artist(
    settings: Settings,
    conn: sqlite3.Connection,
    artist_id: int,
    *,
    sources: DiscoverySources,
) -> ArtistDiscoveryReport:
    """Run the whole pipeline for one artist: collect → dedupe → median → score → store."""
    artist_row = conn.execute(
        "SELECT id, name, mbid, backfill_depth, content_types FROM artist WHERE id = ?",
        (artist_id,),
    ).fetchone()
    if artist_row is None:
        raise ValueError(f"artist {artist_id} does not exist")
    artist_name = str(artist_row["name"])
    artist_mbid = str(artist_row["mbid"]) if artist_row["mbid"] is not None else None
    artist_content_types = (
        str(artist_row["content_types"]) if artist_row["content_types"] is not None else None
    )
    backfill = as_int(artist_row["backfill_depth"]) or settings.backfill_depth

    channels = _channels(conn, artist_id)
    tracks = _track_candidates(conn, artist_id)
    errors: list[str] = []
    raw, counts = _collect(artist_mbid, channels, sources, backfill, errors)

    # Which tracks already have a candidate? Only the rest are worth a search query.
    matched_track_ids: set[int] = set()
    for candidate in raw:
        match, track = match_candidate(candidate, tracks, artist_name, settings)
        if track is not None:
            matched_track_ids.add(track.track_ref_id)

    search_rows = 0
    if sources.enumerator is not None and len(matched_track_ids) < len(tracks):
        queries = 0
        for track in tracks:
            if queries >= MAX_SEARCH_QUERIES:
                break
            if track.track_ref_id in matched_track_ids:
                continue
            queries += 1
            results = sources.enumerator.search_videos(f"{artist_name} {track.title} official")
            for search_video in results:
                search_rows += 1
                found = RawCandidate(
                    video_id=search_video.video_id,
                    title=search_video.title,
                    source="search",
                    duration_s=search_video.duration_s,
                    views=search_video.views,
                    channel_approved=False,
                )
                existing = next((item for item in raw if item.video_id == found.video_id), None)
                if existing is None:
                    raw.append(found)
                else:
                    counts["merged"] += 1
                    index = raw.index(existing)
                    raw[index] = _merge(existing, found)

    weights = ScoreWeights.from_settings(settings)
    median = scoring.artist_median_views(candidate.views for candidate in raw)

    auto = pending = rejected = linked = unlinked = unchanged = 0
    for candidate in raw:
        evaluated = _evaluate(
            settings,
            conn,
            artist_id=artist_id,
            artist_name=artist_name,
            artist_content_types=artist_content_types,
            candidate=candidate,
            tracks=tracks,
            weights=weights,
            median=median,
            prober=sources.prober,
        )
        match, result = evaluated.match, evaluated.result
        classification, policy = evaluated.classification, evaluated.policy
        rule_rejected, outcome = evaluated.rule_rejected, evaluated.outcome
        if outcome in {"preserved", "unchanged"}:
            unchanged += 1
        if policy.held and outcome not in {"unchanged", "preserved"}:
            record_event(
                conn,
                kind="candidate_held",
                artist_id=artist_id,
                video_id=candidate.video_id,
                payload={
                    "score": result.score,
                    "content_class": classification.content_class,
                    "source": classification.source,
                    "marker": classification.marker,
                },
            )
            logger.info(
                "candidate held as non-official content",
                extra={
                    "event": "candidate_held",
                    "artist_id": artist_id,
                    "video_id": candidate.video_id,
                    "score": result.score,
                    "content_class": classification.content_class,
                    "source": classification.source,
                },
            )
        if policy.decision == "auto":
            auto += 1
        elif policy.decision == "pending":
            pending += 1
        else:
            rejected += 1
            if outcome != "unchanged" and not (rule_rejected and outcome == "preserved"):
                reason = {"reason": track_rule.REASON} if rule_rejected else {}
                record_event(
                    conn,
                    kind="candidate_rejected",
                    artist_id=artist_id,
                    video_id=candidate.video_id,
                    payload={
                        "score": result.score,
                        "signals": dict(result.signals),
                        "hard_rejects": list(result.hard_rejects),
                        "source": candidate.source,
                        **reason,
                    },
                )
                logger.info(
                    "candidate rejected",
                    extra={
                        "event": "candidate_rejected",
                        "artist_id": artist_id,
                        "video_id": candidate.video_id,
                        "score": result.score,
                        "hard_rejects": list(result.hard_rejects),
                        "source": candidate.source,
                        **reason,
                    },
                )
        if match.track_ref_id is not None:
            linked += 1
        else:
            unlinked += 1
        if match.version_note:
            logger.info(
                "track match note",
                extra={
                    "event": "track_match_note",
                    "artist_id": artist_id,
                    "video_id": candidate.video_id,
                    "note": match.version_note,
                    "confidence": match.confidence,
                },
            )

    conn.commit()
    report = ArtistDiscoveryReport(
        artist_id=artist_id,
        artist_name=artist_name,
        ytmusic_rows=counts["ytmusic_rows"],
        imvdb_rows=counts["imvdb_rows"],
        channel_rows=counts["channel_rows"],
        search_rows=search_rows,
        merged=counts["merged"],
        auto=auto,
        pending=pending,
        rejected=rejected,
        linked=linked,
        unlinked=unlinked,
        unchanged=unchanged,
        errors=tuple(errors),
    )
    logger.info(
        "artist discovery finished",
        extra={"event": "artist_discovery", **report.as_dict()},
    )
    return report


def eligible_artist_ids(conn: sqlite3.Connection) -> tuple[int, ...]:
    """Enabled artists that have imported tracks and at least one discoverable channel."""
    rows = conn.execute(
        "SELECT a.id FROM artist a WHERE a.enabled = 1 "
        "AND EXISTS (SELECT 1 FROM track_ref t WHERE t.artist_id = a.id) "
        "AND EXISTS (SELECT 1 FROM artist_channel c WHERE c.artist_id = a.id "
        "AND c.role <> 'topic') ORDER BY a.id"
    ).fetchall()
    return tuple(int(row["id"]) for row in rows)


def discover_artists(
    settings: Settings,
    conn: sqlite3.Connection,
    artist_ids: Sequence[int],
    *,
    sources: DiscoverySources | None = None,
) -> DiscoveryReport:
    """Run :func:`discover_artist` for each id, isolating per-artist failures."""
    source_set = sources if sources is not None else build_sources(settings)
    reports: list[ArtistDiscoveryReport] = []
    for artist_id in artist_ids:
        try:
            reports.append(discover_artist(settings, conn, artist_id, sources=source_set))
        except Exception as exc:  # noqa: BLE001 - one artist must not stop the run
            logger.exception(
                "artist discovery failed",
                extra={
                    "event": "artist_discovery_failed",
                    "artist_id": artist_id,
                    "error_type": type(exc).__name__,
                },
            )
            reports.append(
                ArtistDiscoveryReport(artist_id=artist_id, errors=(f"{type(exc).__name__}: {exc}",))
            )
    return DiscoveryReport(artists=tuple(reports))
