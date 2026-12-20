"""YouTube oEmbed title probe: the pre-download real upload title (VIBARR-8).

A YouTube Music candidate's stored title is YT Music metadata, which strips the upload's
"(Official Audio / Lyric Video / Visualizer)" suffix.  The oEmbed endpoint answers with the
real upload ``title`` and needs no authentication.  One short-timeout request with at most
one retry (``PROBE_ATTEMPTS = 2``) — a failure is logged as ``probe_failed`` and returns
``None``; :meth:`OEmbedProber.probe_title` never raises.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Protocol, cast
from urllib.parse import quote

from vibarr.adapters.base import AdapterError, HttpJsonTransport, JsonTransport, as_str

if TYPE_CHECKING:
    from vibarr.config import Settings

logger = logging.getLogger("vibarr.adapters.oembed")

#: The one oEmbed lookup URL template (oembed.org/docs, findings §V8-OPEN QUESTIONS 3).
OEMBED_URL_TEMPLATE: Final[str] = (
    "https://www.youtube.com/oembed?format=json&url="
    "https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3D{video_id}"
)

#: A browser-like User-Agent — the shared MusicBrainz one starts with ``Vibarr/``.
BROWSER_USER_AGENT: Final[str] = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

#: Attempts per probe: one request plus at most one retry.
PROBE_ATTEMPTS: Final[int] = 2


class TitleProber(Protocol):
    """The one probe capability discovery and the backfill need (injected in tests)."""

    def probe_title(self, video_id: str) -> str | None:
        """The upload's real title, or ``None`` when the probe failed."""
        ...


@dataclass(frozen=True, slots=True)
class OEmbedProber:
    """oEmbed title probe over the shared JSON transport; never raises."""

    transport: JsonTransport
    timeout_s: float = 5.0
    attempts: int = PROBE_ATTEMPTS

    def probe_title(self, video_id: str) -> str | None:
        """Look the upload's real ``title`` up by video id; ``None`` on any failure."""
        url = OEMBED_URL_TEMPLATE.format(video_id=quote(video_id, safe=""))
        headers = {"User-Agent": BROWSER_USER_AGENT, "Accept": "application/json"}
        try:
            payload = self.transport.get_json(url, headers=headers)
        except AdapterError as exc:
            self._failed(video_id, exc.error_class)
            return None
        except Exception as exc:  # noqa: BLE001 - a probe never fails discovery
            self._failed(video_id, type(exc).__name__)
            return None
        title: str | None = None
        if isinstance(payload, dict):
            title = as_str(cast("dict[str, object]", payload).get("title"))
        if title is None or not title.strip():
            self._failed(video_id, "missing_title")
            return None
        return title.strip()

    @staticmethod
    def _failed(video_id: str, error_class: str) -> None:
        logger.warning(
            "oEmbed title probe failed",
            extra={
                "event": "probe_failed",
                "video_id": video_id,
                "error_class": error_class,
            },
        )


def build_prober(settings: Settings) -> OEmbedProber:
    """The live prober: configured timeout, two attempts, shared retry policy."""
    timeout = float(settings.probe_timeout_s)
    return OEmbedProber(
        transport=HttpJsonTransport(timeout_s=timeout, attempts=PROBE_ATTEMPTS),
        timeout_s=timeout,
        attempts=PROBE_ATTEMPTS,
    )
