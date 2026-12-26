"""Typed domain models mirroring the SQLite schema in ``migrations/0001_init.sql``.

These are plain, frozen dataclasses: storage code fills them from ``sqlite3.Row`` and passes
them to adapters, scoring and the placement engine.  ``id`` is ``None`` until a row is
inserted.  Timestamps are ISO-8601 UTC strings; SQLite booleans are 0/1 and modelled as
``int`` where the column is an integer flag.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

ChannelRole = Literal["official", "vevo", "topic", "label", "inferred"]
ChannelSource = Literal["lidarr_links", "musicbrainz", "search", "override"]
CandidateSource = Literal["ytmusic_omv", "imvdb", "channel_enum", "search"]
CandidateStatus = Literal["pending", "auto", "approved", "rejected"]
VideoStatus = Literal[
    "discovered",
    "queued",
    "downloading",
    "downloaded",
    "unlinked",
    "failed",
    "skipped",
    "rejected",
    "ignored",
]
VideoDecision = Literal["auto", "approved", "rejected"]
ContentType = Literal["music_video", "live", "lyrics", "concert", "interview", "behind_the_scenes"]
JobType = Literal[
    "sync_artists",
    "sync_tracks",
    "resolve_channels",
    "discover",
    "download",
    "plex_refresh",
    "cleanup",
]
JobState = Literal["queued", "running", "done", "failed", "cancelled", "dead"]


@dataclass(frozen=True, slots=True)
class Artist:
    name: str
    id: int | None = None
    mbid: str | None = None
    sort_name: str | None = None
    lidarr_artist_id: int | None = None
    plex_rating_key: str | None = None
    monitored: int = 1
    enabled: int = 1
    has_track_files: int = 0
    overview: str | None = None
    content_types: str = (
        '{"music_video":true,"live":false,"lyrics":false,"concert":false,'
        '"interview":false,"behind_the_scenes":false}'
    )
    max_videos: int | None = None
    only_matched_track: int = 0
    backfill_depth: int | None = None
    quality_cap: int | None = None
    last_synced_at: str | None = None
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class ArtistChannel:
    artist_id: int
    channel_id: str
    role: ChannelRole
    source: ChannelSource
    id: int | None = None
    url: str | None = None
    verified: int = 0
    approved_by: str | None = None
    added_at: str = ""


@dataclass(frozen=True, slots=True)
class TrackRef:
    artist_id: int
    title: str
    filename: str
    path: str
    id: int | None = None
    lidarr_track_id: int | None = None
    lidarr_album_id: int | None = None
    mbid: str | None = None
    title_variants: str = "[]"
    album_title: str | None = None
    album_year: int | None = None
    duration_ms: int | None = None
    absolute_track_number: int | None = None
    has_file: int = 1
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class Candidate:
    artist_id: int
    video_id: str
    title: str
    source: CandidateSource
    score: int
    signals_json: str
    status: CandidateStatus
    id: int | None = None
    track_ref_id: int | None = None
    song_title: str | None = None
    album: str | None = None
    year: int | None = None
    duration_s: int | None = None
    published_at: str | None = None
    channel_id: str | None = None
    channel_role: str | None = None
    thumb_url: str | None = None
    views: int | None = None
    decided_at: str | None = None
    decided_by: str | None = None
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class Video:
    video_id: str
    artist_id: int
    title: str
    status: VideoStatus
    content_type: ContentType = "music_video"
    track_ref_id: int | None = None
    match_confidence: float | None = None
    version_note: str | None = None
    song_title: str | None = None
    album: str | None = None
    year: int | None = None
    duration_s: int | None = None
    published_at: str | None = None
    views: int | None = None
    channel_id: str | None = None
    uploader: str | None = None
    thumb_url: str | None = None
    description: str | None = None
    score: int | None = None
    signals_json: str | None = None
    decision: VideoDecision | None = None
    path: str | None = None
    size_bytes: int | None = None
    quality: str | None = None
    error_class: str | None = None
    yt_dlp_version: str | None = None
    downloaded_at: str | None = None
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class Job:
    type: JobType
    state: JobState
    id: int | None = None
    payload_json: str = "{}"
    attempts: int = 0
    max_attempts: int = 3
    priority: int = 0
    next_attempt_at: str | None = None
    log_path: str | None = None
    error: str | None = None
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class Setting:
    key: str
    value_json: str
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class Event:
    ts: str
    kind: str
    id: int | None = None
    artist_id: int | None = None
    video_id: str | None = None
    job_id: int | None = None
    payload_json: str = field(default="{}")
