"""YouTube Music adapter — the primary discovery source (plan §0.8 / §M2.1).

The chain is the one the research pinned down (findings §2 correction 1): the artist's
``videos`` shelf gives a ``browseId`` but **no** ``videoType``; the type only exists on the
rows returned by ``get_playlist(browseId)``.  So:

1. ``get_artist(channel_id)`` → ``videos.browseId`` + the shelf rows (which carry
   ``"358M"``-style ``views`` strings);
2. ``get_playlist(browseId)["tracks"]`` → rows with ``videoType``;
3. join every playlist row on ``videoId`` with its shelf row so the view count survives —
   ``get_playlist`` returns ``views = None`` for artist-video playlists in ytmusicapi 1.12.4
   (``parsers/playlists.py`` populates ``views`` only for album track lists).

Only ``MUSIC_VIDEO_TYPE_OMV`` rows are returned: ``ATV`` is audio-only and ``UGC`` is not
official (plan §M2.1).  View strings are normalised (``211K`` → ``211000``); a row missing
from the shelf keeps ``views = None`` so the scoring median rule degrades honestly.

Every call goes through :meth:`YtMusicAdapter._document`, which applies the shared retry
policy and a hard wall-clock bound.  ``ytmusicapi`` takes no timeout argument, so the bound
is enforced by running the call in a single-worker pool and giving up on the future — a
hung socket can never stall a sweep.  Tests inject a fake client implementing
:class:`YTMusicProtocol`; nothing here touches the network unless :meth:`live` built it.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Protocol, cast

from vibarr.adapters.base import (
    AdapterError,
    as_dict,
    as_int,
    as_list,
    as_str,
    build_retrying,
)

logger = logging.getLogger("vibarr.adapters.ytmusic")

#: The catalogue marker that makes a row an official music video.
OMV = "MUSIC_VIDEO_TYPE_OMV"
#: Audio-only rows ("Art Track") — nothing to download.
ATV = "MUSIC_VIDEO_TYPE_ATV"

#: ``"2.4B"`` / ``"211K"`` / ``"1,234"`` → int.
_VIEWS_RE = re.compile(r"^([\d.,]+)\s*([KMB])?$", re.IGNORECASE)
_VIEWS_MULTIPLIER: dict[str, int] = {"K": 1000, "M": 1_000_000, "B": 1_000_000_000}


class YTMusicProtocol(Protocol):
    """The two ytmusicapi calls discovery needs (structural; a fake satisfies it)."""

    def get_artist(self, channel_id: str) -> Mapping[str, object]:
        """Artist page: ``videos`` shelf with a ``browseId`` and view strings."""
        ...

    def get_playlist(self, playlist_id: str, limit: int | None = None) -> Mapping[str, object]:
        """Playlist/artist-videos listing: rows carrying ``videoType``."""
        ...


@dataclass(frozen=True, slots=True)
class YtMusicVideo:
    """One official music video row, shelf-joined."""

    video_id: str
    title: str
    video_type: str
    views: int | None
    duration_s: int | None
    album: str | None
    year: int | None
    thumb_url: str | None
    artists: tuple[str, ...]


def parse_views(value: object) -> int | None:
    """Normalise a YouTube view string (``"211K"``, ``"2.4B"``, ``"1,234"``) to an integer."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = as_str(value)
    if text is None:
        return None
    match = _VIEWS_RE.match(text.strip())
    if match is None:
        return None
    number, suffix = match.group(1), match.group(2)
    try:
        parsed = float(number.replace(",", ""))
    except ValueError:
        return None
    multiplier = _VIEWS_MULTIPLIER.get((suffix or "").upper(), 1)
    return int(round(parsed * multiplier))


def _thumb_url(row: Mapping[str, object]) -> str | None:
    thumbnails = row.get("thumbnails")
    if not isinstance(thumbnails, list) or not thumbnails:
        return None
    last = thumbnails[-1]
    if not isinstance(last, dict):
        return None
    return as_str(last.get("url"))


def _artist_names(row: Mapping[str, object]) -> tuple[str, ...]:
    raw = row.get("artists")
    if not isinstance(raw, list):
        return ()
    names: list[str] = []
    for entry in raw:
        name = as_str(entry.get("name")) if isinstance(entry, dict) else as_str(entry)
        if name:
            names.append(name)
    return tuple(names)


class YtMusicAdapter:
    """Read-only YouTube Music browse adapter with retry and a wall-clock bound."""

    def __init__(
        self,
        client: YTMusicProtocol,
        *,
        timeout_s: float = 30.0,
        attempts: int = 3,
    ) -> None:
        self._client = client
        self._timeout_s = timeout_s
        self._retrying = build_retrying(attempts)

    @classmethod
    def live(cls, *, timeout_s: float = 30.0) -> YtMusicAdapter:
        """Build an unauthenticated client (discovery needs no operator cookie)."""
        from ytmusicapi import YTMusic

        return cls(cast("YTMusicProtocol", YTMusic()), timeout_s=timeout_s)

    def artist_videos(self, channel_id: str) -> tuple[YtMusicVideo, ...]:
        """Every ``OMV`` row for one artist channel, shelf views joined and normalised."""
        artist = as_dict(
            self._document("get_artist", lambda: self._client.get_artist(channel_id)),
            context="get_artist",
        )
        shelf = artist.get("videos")
        if not isinstance(shelf, dict):
            return ()
        browse_id = as_str(shelf.get("browseId"))
        if not browse_id:
            return ()
        shelf_views: dict[str, int | None] = {}
        shelf_thumbs: dict[str, str | None] = {}
        for raw_row in as_list(shelf.get("results") or [], context="artist.videos.results"):
            row = as_dict(raw_row, context="artist.videos.results[]")
            video_id = as_str(row.get("videoId"))
            if not video_id:
                continue
            shelf_views[video_id] = parse_views(row.get("views"))
            shelf_thumbs[video_id] = _thumb_url(row)

        playlist = as_dict(
            self._document("get_playlist", lambda: self._client.get_playlist(browse_id)),
            context="get_playlist",
        )
        videos: list[YtMusicVideo] = []
        for raw_row in as_list(playlist.get("tracks") or [], context="playlist.tracks"):
            row = as_dict(raw_row, context="playlist.tracks[]")
            video_id = as_str(row.get("videoId"))
            if not video_id:
                continue
            video_type = as_str(row.get("videoType")) or ""
            if video_type != OMV:
                continue
            videos.append(
                YtMusicVideo(
                    video_id=video_id,
                    title=as_str(row.get("title")) or "",
                    video_type=video_type,
                    views=shelf_views.get(video_id),
                    duration_s=as_int(row.get("duration_seconds")),
                    album=as_str(row.get("album")),
                    year=as_int(row.get("year")),
                    thumb_url=shelf_thumbs.get(video_id) or _thumb_url(row),
                    artists=_artist_names(row),
                )
            )
        logger.info(
            "ytmusic shelf collected",
            extra={
                "event": "ytmusic_videos",
                "channel_id": channel_id,
                "rows": len(videos),
                "with_views": sum(1 for video in videos if video.views is not None),
            },
        )
        return tuple(videos)

    def _document(self, operation: str, call: Callable[[], object]) -> object:
        """Run one client call under the retry policy and the wall-clock bound."""
        try:
            return self._retrying(self._attempt, operation, call)
        except AdapterError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalise every client failure
            raise AdapterError("transport", f"{operation}: {type(exc).__name__}") from exc

    def _attempt(self, operation: str, call: Callable[[], object]) -> object:
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ytmusic")
        try:
            future = executor.submit(call)
            try:
                return future.result(timeout=self._timeout_s)
            except TimeoutError as exc:
                raise AdapterError(
                    "transport", f"{operation} exceeded {self._timeout_s:.0f}s"
                ) from exc
            except AdapterError:
                raise
            except Exception as exc:  # noqa: BLE001 - requests/parse failures are transient here
                raise AdapterError("transport", f"{operation}: {type(exc).__name__}") from exc
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
