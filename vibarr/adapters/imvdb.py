"""IMVDb API v1 adapter — the optional secondary discovery source (plan §0.8 / §M2.1).

IMVDb is **default off** (``VIBARR_IMVDB_ENABLED``) and its search endpoints are shut down
(findings §7), so the usable path is entity-id driven:

* ``GET /entity/{id}?include=artist_videos`` → the artist's videos (song title, year,
  artists) — no YouTube ids yet;
* ``GET /video/{id}?include=sources`` → ``sources[]``; the canonical YouTube id is the entry
  with ``source == "youtube"`` **and** ``is_primary`` — never a secondary source.

Entity ids come from the operator's ``VIBARR_IMVDB_ENTITY_CSV`` (``mbid,imvdb_entity_id``),
which is why the whole source degrades to "absent" without one.  Nothing here raises when the
source is unconfigured: :func:`build_imvdb` returns ``None`` and discovery simply skips it.
"""

from __future__ import annotations

import csv
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from vibarr.adapters.base import (
    FixtureTransport,
    JsonTransport,
    as_dict,
    as_int,
    as_list,
    as_str,
    build_retrying,
)

logger = logging.getLogger("vibarr.adapters.imvdb")

#: v1 base URL; v1 is announced for retirement "at some point in 2027" (findings §7).
BASE_URL = "https://imvdb.com/api/v1"

#: Auth header mandated by the vendor ("required or else your request will be returned 403").
API_KEY_HEADER = "IMVDB-APP-KEY"

#: A per-artist cap so one huge entity cannot flood a sweep.
DEFAULT_MAX_VIDEOS = 30


@dataclass(frozen=True, slots=True)
class ImvdbVideo:
    """One IMVDb video row, joined with its primary YouTube source."""

    imvdb_id: int
    song_title: str
    year: int | None
    artists: tuple[str, ...]
    youtube_id: str | None
    director: str | None


def _names(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    names: list[str] = []
    for entry in value:
        name = as_str(entry.get("name")) if isinstance(entry, dict) else as_str(entry)
        if name:
            names.append(name)
    return tuple(names)


def primary_youtube_id(document: Mapping[str, object]) -> str | None:
    """The ``source == "youtube" && is_primary`` id, or ``None``."""
    for raw_source in as_list(document.get("sources") or [], context="video.sources"):
        source = as_dict(raw_source, context="video.sources[]")
        if as_str(source.get("source")) != "youtube":
            continue
        if source.get("is_primary") is not True:
            continue
        candidate = source.get("source_data")
        if isinstance(candidate, int):
            return str(candidate)
        text = as_str(candidate)
        if text:
            return text
    return None


class ImvdbAdapter:
    """Read-only IMVDb client: entity videos plus per-video primary source lookup."""

    def __init__(
        self,
        transport: JsonTransport,
        api_key: str,
        *,
        base_url: str = BASE_URL,
        attempts: int = 3,
        max_videos: int = DEFAULT_MAX_VIDEOS,
    ) -> None:
        self._transport = transport
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._max_videos = max_videos
        self._retrying = build_retrying(attempts)

    @classmethod
    def from_fixtures(
        cls,
        directory: Path,
        routes: Mapping[str, str],
        *,
        api_key: str = "fixture-key",
        attempts: int = 1,
    ) -> ImvdbAdapter:
        """Replay recorded JSON — tests never touch the network (plan §0.8)."""
        return cls(
            FixtureTransport(directory, routes), api_key, attempts=attempts, base_url=BASE_URL
        )

    def _get(self, path: str) -> Mapping[str, object]:
        url = f"{self._base_url}{path}"
        document = self._retrying(
            lambda: self._transport.get_json(url, headers={API_KEY_HEADER: self._api_key})
        )
        return as_dict(document, context=path)

    def artist_videos(self, entity_id: int) -> tuple[ImvdbVideo, ...]:
        """The entity's videos, each joined with its primary YouTube id (``None`` if absent)."""
        document = self._get(f"/entity/{entity_id}?include=artist_videos")
        block = document.get("artist_videos")
        if not isinstance(block, dict):
            return ()
        rows = as_list(block.get("videos") or [], context="artist_videos.videos")
        videos: list[ImvdbVideo] = []
        for raw_row in rows[: self._max_videos]:
            row = as_dict(raw_row, context="artist_videos.videos[]")
            imvdb_id = as_int(row.get("id"))
            if imvdb_id is None:
                continue
            song_title = as_str(row.get("song_title"))
            if not song_title:
                continue
            detail = self._video_document(imvdb_id)
            videos.append(
                ImvdbVideo(
                    imvdb_id=imvdb_id,
                    song_title=song_title,
                    year=as_int(detail.get("year")) or as_int(row.get("year")),
                    artists=_names(row.get("artists")),
                    youtube_id=primary_youtube_id(detail),
                    director=_director_name(detail),
                )
            )
        logger.info(
            "imvdb entity collected",
            extra={
                "event": "imvdb_entity",
                "entity_id": entity_id,
                "rows": len(videos),
                "with_youtube": sum(1 for video in videos if video.youtube_id),
            },
        )
        return tuple(videos)

    def _video_document(self, imvdb_id: int) -> Mapping[str, object]:
        document = self._get(f"/video/{imvdb_id}?include=sources")
        nested = document.get("video")
        if isinstance(nested, dict):
            return as_dict(nested, context="video")
        return document


def _director_name(document: Mapping[str, object]) -> str | None:
    directors = document.get("directors")
    if isinstance(directors, list) and directors:
        first = directors[0]
        if isinstance(first, dict):
            return as_str(first.get("name"))
    return as_str(document.get("director"))


def entity_id_map(path: Path) -> dict[str, int]:
    """Read the operator's ``mbid,imvdb_entity_id`` CSV into a lookup.

    Missing file, blank lines and malformed rows are skipped: the source is optional and
    must never stop a sweep.
    """
    mapping: dict[str, int] = {}
    try:
        with path.open(newline="", encoding="utf-8") as handle:
            for row in csv.reader(handle):
                if len(row) < 2:
                    continue
                mbid = row[0].strip()
                raw_id = row[1].strip()
                if not mbid or not raw_id:
                    continue
                try:
                    mapping[mbid] = int(raw_id)
                except ValueError:
                    continue
    except OSError:
        logger.warning(
            "imvdb entity csv unreadable; IMVDb discovery skipped",
            extra={"event": "imvdb_csv_missing"},
        )
        return {}
    return mapping
