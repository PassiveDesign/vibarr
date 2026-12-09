"""MusicBrainz ``ws/2`` adapter: artist URL relationships, rate limited to 1 req/s.

``GET /ws/2/artist/{mbid}?inc=url-rels&fmt=json`` returns ``relations[]`` with a ``type``
and a ``url.resource``.  The adapter returns the YouTube-ish resources; the caller
normalises them into canonical channel ids.  A descriptive User-Agent is mandatory and a
client-side limiter enforces the documented one-call-per-second ceiling.  Results are
cached indefinitely by storing the resolved channel rows (``artist_channel`` is the cache —
once an artist is seeded it is never queried again).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path

from vibarr.adapters.base import (
    USER_AGENT,
    FixtureTransport,
    JsonTransport,
    as_dict,
    as_list,
    as_str,
)

_MBID_FIXTURE = "00000000-0000-0000-0000-000000000004"


class RateLimiter:
    """At most one call per ``min_interval_s`` seconds, across threads."""

    def __init__(
        self,
        min_interval_s: float = 1.0,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._min_interval_s = max(0.0, min_interval_s)
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._last_call = float("-inf")

    def wait(self) -> None:
        """Block until the next call is allowed, then reserve the slot."""
        if self._min_interval_s <= 0:
            return
        with self._lock:
            now = self._clock()
            remaining = self._min_interval_s - (now - self._last_call)
            if remaining > 0:
                self._sleep(remaining)
                now = self._clock()
            self._last_call = now


class MusicBrainzAdapter:
    """Typed client for the one MusicBrainz lookup this milestone needs."""

    BASE_URL = "https://musicbrainz.org"

    def __init__(
        self,
        transport: JsonTransport,
        *,
        min_interval_s: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._transport = transport
        self._limiter = RateLimiter(min_interval_s, clock=clock, sleep=sleep)

    @classmethod
    def from_fixtures(cls, directory: Path | None = None) -> MusicBrainzAdapter:
        """Adapter backed by recorded MusicBrainz fixtures with the limiter disabled."""
        root = directory if directory is not None else Path("tests/fixtures/musicbrainz")
        transport = FixtureTransport(
            root,
            {
                f"GET /ws/2/artist/{_MBID_FIXTURE}?fmt=json&inc=url-rels": ("artist_url_rels.json"),
            },
        )
        return cls(transport, min_interval_s=0.0)

    def youtube_urls(self, mbid: str) -> tuple[str, ...]:
        """Every ``youtube`` / ``youtube music`` URL related to ``mbid``."""
        self._limiter.wait()
        payload = self._transport.get_json(
            f"{self.BASE_URL}/ws/2/artist/{mbid}?inc=url-rels&fmt=json",
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        relations = as_dict(payload, context="musicbrainz artist").get("relations")
        if relations is None:
            return ()
        urls: list[str] = []
        for relation in as_list(relations, context="musicbrainz relations"):
            data = as_dict(relation, context="musicbrainz relation")
            relation_type = (as_str(data.get("type")) or "").lower()
            if "youtube" not in relation_type:
                continue
            url_data = data.get("url")
            if not isinstance(url_data, dict):
                continue
            resource = as_str(as_dict(url_data, context="musicbrainz url").get("resource"))
            if resource:
                urls.append(resource)
        return tuple(urls)
