"""Read-only Lidarr ``/api/v1`` adapter.

The class exposes no mutating method — Lidarr is a source of truth, never a target
(plan §M1: "read-only — never write back").  Artists come from ``/api/v1/artist`` (a plain
array), tracks from ``/api/v1/track?artistId=``.  Lidarr's track resource does not always
carry an embedded ``trackFile`` object (the live instance omits it even with
``includeTrackFiles=true``), so file paths are joined from ``/api/v1/trackfile?artistId=``
on ``trackFileId`` when the embedded object is absent.  The exact ``trackFile.path`` Lidarr
reports — including the filename its rename scheme produced — is what lands in
``track_ref.path`` / ``track_ref.filename``; it is never re-derived.

``duration`` is milliseconds (proven on the live instance by the M1 verification probe:
integer values in the 13 440 – 395 066 range for 13 s interludes to 6.5 min tracks).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from vibarr.adapters.base import (
    AdapterError,
    FixtureTransport,
    JsonTransport,
    as_bool,
    as_dict,
    as_int,
    as_list,
    as_str,
    mandatory_int,
    mandatory_str,
)

logger = logging.getLogger("vibarr.adapters.lidarr")

API_SUFFIX = "/api/v1"


@dataclass(frozen=True, slots=True)
class LidarrLink:
    """One ``links[]`` entry on an artist (e.g. a ``youtube`` URL)."""

    name: str
    url: str


@dataclass(frozen=True, slots=True)
class LidarrArtist:
    """The subset of Lidarr's ``ArtistResource`` this milestone consumes."""

    id: int
    name: str
    mbid: str | None
    sort_name: str | None
    monitored: bool
    overview: str | None
    links: tuple[LidarrLink, ...]
    track_file_count: int
    total_track_count: int | None = None


@dataclass(frozen=True, slots=True)
class LidarrTrack:
    """The subset of Lidarr's ``TrackResource`` the import needs."""

    id: int
    artist_id: int
    album_id: int | None
    mbid: str | None
    title: str
    duration_ms: int | None
    absolute_track_number: int | None
    has_file: bool
    track_file_id: int | None
    path: str | None


@dataclass(frozen=True, slots=True)
class LidarrAlbum:
    """Album title and year, joined onto ``track_ref``."""

    id: int
    title: str
    year: int | None


def api_root(base_url: str) -> str:
    """``base_url`` normalised to end in exactly one ``/api/v1``."""
    base = base_url.rstrip("/")
    return base if base.endswith(API_SUFFIX) else base + API_SUFFIX


class LidarrAdapter:
    """Typed, read-only client for the Lidarr v1 API."""

    def __init__(self, base_url: str, api_key: str, transport: JsonTransport) -> None:
        self._root = api_root(base_url)
        self._transport = transport
        self._headers: dict[str, str] = {
            "X-Api-Key": api_key,
            "Accept": "application/json",
        }

    @classmethod
    def from_fixtures(cls, directory: Path | None = None) -> LidarrAdapter:
        """Adapter backed by the recorded Lidarr fixtures (tests only)."""
        root = directory if directory is not None else Path("tests/fixtures/lidarr")
        transport = FixtureTransport(
            root,
            {
                "GET /api/v1/artist": "artist_list.json",
                "GET /api/v1/track?artistId=1": "tracks_artist_1.json",
                "GET /api/v1/track?artistId=2": "tracks_artist_2.json",
                "GET /api/v1/track?artistId=3": "tracks_artist_3.json",
                "GET /api/v1/track?artistId=4": "tracks_artist_4.json",
                "GET /api/v1/trackfile?artistId=1": "trackfiles_artist_1.json",
                "GET /api/v1/album?artistId=1": "albums_artist_1.json",
                "GET /api/v1/album?artistId=2": "albums_artist_2.json",
                "GET /api/v1/album?artistId=3": "albums_artist_3.json",
                "GET /api/v1/album?artistId=4": "albums_artist_4.json",
            },
        )
        return cls("http://lidarr.example.test:8686", "fixture-key", transport)

    def artists(self) -> tuple[LidarrArtist, ...]:
        """Every artist in Lidarr, in API order."""
        payload = self._get("/artist")
        return tuple(_parse_artist(item) for item in as_list(payload, context="artist list"))

    def tracks(self, artist_id: int) -> tuple[LidarrTrack, ...]:
        """Every track Lidarr knows for ``artist_id``, with resolved file paths."""
        payload = self._get(f"/track?artistId={artist_id}")
        raw = as_list(payload, context=f"track list {artist_id}")
        parsed = [_parse_track(item, artist_id) for item in raw]

        paths: dict[int, str] | None = None
        resolved: list[LidarrTrack] = []
        for track in parsed:
            if track.has_file and track.path is None and track.track_file_id is not None:
                if paths is None:
                    paths = self.track_files(artist_id)
                path = paths.get(track.track_file_id)
                if path is None:
                    logger.warning(
                        "track file missing from Lidarr trackfile listing",
                        extra={
                            "event": "lidarr_track_file_missing",
                            "artist_id": artist_id,
                            "track_id": track.id,
                        },
                    )
                resolved.append(_with_path(track, path))
            else:
                resolved.append(track)
        return tuple(resolved)

    def track_files(self, artist_id: int) -> dict[int, str]:
        """``trackFileId`` → absolute path for every file of ``artist_id``."""
        payload = self._get(f"/trackfile?artistId={artist_id}")
        files: dict[int, str] = {}
        for item in as_list(payload, context=f"trackfile list {artist_id}"):
            data = as_dict(item, context="trackfile")
            file_id = as_int(data.get("id"))
            path = as_str(data.get("path"))
            if file_id is not None and path:
                files[file_id] = path
        return files

    def albums(self, artist_id: int) -> dict[int, LidarrAlbum]:
        """``albumId`` → title/year for every album of ``artist_id``."""
        payload = self._get(f"/album?artistId={artist_id}")
        albums: dict[int, LidarrAlbum] = {}
        for item in as_list(payload, context=f"album list {artist_id}"):
            data = as_dict(item, context="album")
            album_id = as_int(data.get("id"))
            title = as_str(data.get("title")) or ""
            if album_id is None or not title:
                continue
            albums[album_id] = LidarrAlbum(
                id=album_id, title=title, year=_release_year(data.get("releaseDate"))
            )
        return albums

    def _get(self, path: str) -> object:
        return self._transport.get_json(self._root + path, headers=self._headers)


def _parse_artist(item: object) -> LidarrArtist:
    data = as_dict(item, context="artist")
    stats: Mapping[str, object] = {}
    raw_stats = data.get("statistics")
    if isinstance(raw_stats, dict):
        stats = as_dict(raw_stats, context="artist statistics")

    links: list[LidarrLink] = []
    raw_links = data.get("links")
    if isinstance(raw_links, list):
        for entry in as_list(raw_links, context="artist links"):
            link = as_dict(entry, context="artist link")
            name = as_str(link.get("name")) or ""
            url = as_str(link.get("url")) or ""
            if name and url:
                links.append(LidarrLink(name=name, url=url))

    return LidarrArtist(
        id=mandatory_int(data.get("id"), context="artist"),
        name=mandatory_str(data.get("artistName"), context="artist"),
        mbid=as_str(data.get("foreignArtistId")) or None,
        sort_name=as_str(data.get("sortName")) or None,
        monitored=as_bool(data.get("monitored"), default=True),
        overview=as_str(data.get("overview")) or None,
        links=tuple(links),
        track_file_count=as_int(stats.get("trackFileCount")) or 0,
        total_track_count=as_int(stats.get("totalTrackCount")),
    )


def _parse_track(item: object, artist_id: int) -> LidarrTrack:
    data = as_dict(item, context="track")
    track_file_id = as_int(data.get("trackFileId"))
    has_file_flag = as_bool(data.get("hasFile"))
    has_file = has_file_flag and track_file_id is not None and track_file_id > 0

    path: str | None = None
    raw_file = data.get("trackFile")
    if isinstance(raw_file, dict):
        file_data = as_dict(raw_file, context="trackFile")
        path = as_str(file_data.get("path")) or None

    return LidarrTrack(
        id=mandatory_int(data.get("id"), context="track"),
        artist_id=as_int(data.get("artistId")) or artist_id,
        album_id=as_int(data.get("albumId")),
        mbid=as_str(data.get("foreignRecordingId")) or None,
        title=mandatory_str(data.get("title"), context="track"),
        duration_ms=as_int(data.get("duration")),
        absolute_track_number=as_int(data.get("absoluteTrackNumber")),
        has_file=has_file,
        track_file_id=track_file_id,
        path=path,
    )


def _with_path(track: LidarrTrack, path: str | None) -> LidarrTrack:
    return LidarrTrack(
        id=track.id,
        artist_id=track.artist_id,
        album_id=track.album_id,
        mbid=track.mbid,
        title=track.title,
        duration_ms=track.duration_ms,
        absolute_track_number=track.absolute_track_number,
        has_file=track.has_file if path is not None else False,
        track_file_id=track.track_file_id,
        path=path,
    )


def _release_year(value: object) -> int | None:
    text = as_str(value)
    if text is None or len(text) < 4:
        return None
    try:
        return int(text[:4])
    except ValueError:
        return None


def ensure_track_path(track: LidarrTrack) -> str:
    """The file path for an importable track; raises when Lidarr reported none."""
    if track.path is None:
        raise AdapterError("missing_track_path", f"track {track.id}")
    return track.path
