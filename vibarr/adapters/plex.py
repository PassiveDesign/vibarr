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
from typing import Protocol
from urllib.parse import quote_plus

from vibarr.adapters.base import (
    AdapterError,
    FixtureTransport,
    JsonTransport,
    StatusTransport,
    as_dict,
    as_list,
    as_str,
    mandatory_str,
)

logger = logging.getLogger("vibarr.adapters.plex")

MBID_PREFIX = "mbid://"


class PlexTransport(JsonTransport, StatusTransport, Protocol):
    """A transport that can both decode JSON and report a bare status.

    The refresh endpoints answer with an empty body, so :mod:`vibarr.adapters.base`'s
    ``StatusTransport`` is required alongside the JSON one; both concrete transports
    (:class:`HttpJsonTransport`, :class:`FixtureTransport`) implement it.
    """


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
    """Typed client for the Plex Media Server HTTP API.

    Reads (sections, artists) use the JSON transport; the two refresh calls in M4 use the
    status transport because Plex answers them with an empty body.
    """

    def __init__(self, base_url: str, token: str, transport: PlexTransport) -> None:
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
                "GET /library/sections/1/refresh": "refresh.json",
                "PUT /library/metadata/901/refresh": "refresh.json",
                "PUT /library/metadata/902/refresh": "refresh.json",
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
        """Every artist in the music section ``section_id``.

        ``ratingKey`` is the only mandatory field.  Plex returns artists whose ``title`` is
        empty (for example a ``local://`` stub whose metadata has never been fetched), and
        refusing the whole listing over one of those would stop every refresh — such rows
        keep an empty name and are simply never matched by name.
        """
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
                    name=as_str(data.get("title")) or "",
                    mbid=_mbid_from_guids(guids),
                    guids=guids,
                )
            )
        return tuple(artists)

    def artist_section(self) -> PlexSection | None:
        """The first ``type="artist"`` section, for ``VIBARR_PLEX_SECTION_ID=0``."""
        return next((section for section in self.sections() if section.type == "artist"), None)

    def refresh_section(self, section_id: int, path: Path | None = None) -> int:
        """Scan one library section — or just ``path`` inside it (plan §M4.1, findings §4a).

        ``GET /library/sections/{id}/refresh?path=<urlencoded>`` is the vendor-documented
        *partial* scan; without ``path`` it is a full section scan.  Both return an empty
        body, so the status is the only useful output.  Probed live: ``200`` either way.
        """
        suffix = "" if path is None else f"?path={quote_plus(str(path))}"
        return self._transport.request_status(
            f"{self._root}/library/sections/{section_id}/refresh{suffix}",
            method="GET",
            headers=self._headers,
        )

    def refresh_metadata(self, rating_key: str) -> int:
        """Refresh one item's metadata by ``ratingKey``.

        This is a **PUT**.  Findings §4c listed the item refresh as unverified and the plan
        assumed a ``GET``; the M4 probe against a live server answered ``GET → 404`` and
        ``PUT → 200``, so ``PUT`` is what this client sends.  A scan alone does not attach a
        newly placed local video to the artist, which is why this call exists at all.
        """
        return self._transport.request_status(
            f"{self._root}/library/metadata/{rating_key}/refresh",
            method="PUT",
            headers=self._headers,
        )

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
