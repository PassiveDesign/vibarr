"""Read-only Plex adapter: sections and the artist listing with MBIDs.

``GET /library/sections`` lists the libraries; ``GET /library/sections/{id}/all?type=8``
lists artists (type 8), and ``includeGuids=1`` adds ``Guid`` children whose ``mbid://…``
entry is the MusicBrainz id.  When no inline MBID is present the caller falls back to a
norm-equal name match (plan §M1).  The token travels in the ``X-Plex-Token`` header and is
never put in a URL, so it cannot leak through request logging.

Refresh endpoints are not used at this milestone — Plex is read-only until M4.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from vibarr.adapters.base import (
    AdapterError,
    FixtureTransport,
    JsonTransport,
    as_dict,
    as_list,
    as_str,
    mandatory_str,
)

logger = logging.getLogger("vibarr.adapters.plex")

MBID_PREFIX = "mbid://"


@dataclass(frozen=True, slots=True)
class PlexSection:
    """One library section."""

    key: str
    type: str
    title: str


@dataclass(frozen=True, slots=True)
class PlexArtist:
    """One artist item from a music section."""

    rating_key: str
    name: str
    mbid: str | None
    guids: tuple[str, ...]


class PlexAdapter:
    """Typed, read-only client for the Plex Media Server HTTP API."""

    def __init__(self, base_url: str, token: str, transport: JsonTransport) -> None:
        self._root = base_url.rstrip("/")
        self._transport = transport
        self._headers: dict[str, str] = {
            "X-Plex-Token": token,
            "Accept": "application/json",
        }

    @classmethod
    def from_fixtures(cls, directory: Path | None = None) -> PlexAdapter:
        """Adapter backed by the recorded Plex fixtures (tests only)."""
        root = directory if directory is not None else Path("tests/fixtures/plex")
        transport = FixtureTransport(
            root,
            {
                "GET /library/sections": "sections.json",
                "GET /library/sections/1/all?includeGuids=1&type=8": "artists_section_1.json",
            },
        )
        return cls("http://plex.example.test:32400", "fixture-token", transport)

    def sections(self) -> tuple[PlexSection, ...]:
        """Every library section on the server."""
        payload = self._get("/library/sections")
        container = as_dict(payload, context="sections")
        media_container = as_dict(container.get("MediaContainer"), context="sections")
        raw = media_container.get("Directory")
        directories = as_list(raw, context="sections") if raw is not None else []
        sections: list[PlexSection] = []
        for entry in directories:
            data = as_dict(entry, context="section")
            sections.append(
                PlexSection(
                    key=mandatory_str(data.get("key"), context="section"),
                    type=as_str(data.get("type")) or "",
                    title=as_str(data.get("title")) or "",
                )
            )
        return tuple(sections)

    def artists(self, section_id: int) -> tuple[PlexArtist, ...]:
        """Every artist in the music section ``section_id``."""
        payload = self._get(f"/library/sections/{section_id}/all?type=8&includeGuids=1")
        container = as_dict(payload, context=f"artists section {section_id}")
        media_container = as_dict(container.get("MediaContainer"), context="artists")
        raw = media_container.get("Metadata")
        entries = as_list(raw, context="artists") if raw is not None else []
        artists: list[PlexArtist] = []
        for entry in entries:
            data = as_dict(entry, context="artist")
            guids = _guids(data.get("Guid"))
            artists.append(
                PlexArtist(
                    rating_key=mandatory_str(data.get("ratingKey"), context="artist"),
                    name=mandatory_str(data.get("title"), context="artist"),
                    mbid=_mbid_from_guids(guids),
                    guids=guids,
                )
            )
        return tuple(artists)

    def artist_section(self) -> PlexSection | None:
        """The first ``type="artist"`` section, for ``VIBARR_PLEX_SECTION_ID=0``."""
        return next((section for section in self.sections() if section.type == "artist"), None)

    def _get(self, path: str) -> object:
        return self._transport.get_json(self._root + path, headers=self._headers)


def _guids(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    raw = as_list(value, context="artist guid")
    guids: list[str] = []
    for entry in raw:
        data = as_dict(entry, context="artist guid")
        guid = as_str(data.get("id"))
        if guid:
            guids.append(guid)
    return tuple(guids)


def _mbid_from_guids(guids: tuple[str, ...]) -> str | None:
    for guid in guids:
        if guid.startswith(MBID_PREFIX):
            return guid[len(MBID_PREFIX) :]
    return None


def section_key_or_raise(adapter: PlexAdapter, configured: int) -> int:
    """The configured section key, or the discovered artist section (plan §0.4)."""
    if configured > 0:
        return configured
    section = adapter.artist_section()
    if section is None:
        raise AdapterError("plex_section_missing", "no artist-type library section")
    try:
        return int(section.key)
    except ValueError as exc:
        raise AdapterError("plex_section_missing", "non-numeric section key") from exc
