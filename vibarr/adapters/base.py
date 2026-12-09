"""Shared adapter plumbing: errors, the tenacity retry policy, transports and JSON narrowing.

Every external service sits behind one adapter (:mod:`vibarr.adapters.lidarr`,
``plex``, ``musicbrainz``, …).  The transport is injectable: production code uses
:class:`HttpJsonTransport`, tests use :class:`FixtureTransport`, which serves hand-written
JSON from ``tests/fixtures/<service>/`` and raises ``AdapterError('fixture_missing')`` for
anything not recorded — so a test can never reach the network.

Retry policy (plan §0.8): three attempts, exponential backoff 1s → 2s → 4s with ±25 %
jitter, retrying transport errors, HTTP 429 and 5xx only — never another 4xx.
"""

from __future__ import annotations

import json
import logging
import random
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Protocol, cast
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
from tenacity import RetryCallState, Retrying, retry_if_exception, stop_after_attempt

logger = logging.getLogger("vibarr.adapters")

#: HTTP statuses worth another attempt (rate limiting and server-side failures).
RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})

#: ``AdapterError.error_class`` values the retry policy treats as transient.
RETRYABLE_ERROR_CLASSES: frozenset[str] = frozenset({"transport", "http_retryable"})

#: Descriptive User-Agent mandated by MusicBrainz (plan §0.8).
USER_AGENT = "Vibarr/0.1.0 (https://github.com/passivedesign/vibarr)"


class AdapterError(Exception):
    """One external call failed; ``error_class`` classifies it for retry and logging."""

    def __init__(self, error_class: str, message: str = "") -> None:
        super().__init__(f"{error_class}: {message}" if message else error_class)
        self.error_class = error_class


class JsonTransport(Protocol):
    """Minimal GET-a-JSON-document transport shared by every adapter."""

    def get_json(self, url: str, *, headers: Mapping[str, str]) -> object:
        """Return the decoded JSON document at ``url`` or raise :class:`AdapterError`."""
        ...


def is_retryable(exc: BaseException) -> bool:
    """True for transient failures (transport errors, HTTP 429/5xx)."""
    return isinstance(exc, AdapterError) and exc.error_class in RETRYABLE_ERROR_CLASSES


def jittered_wait(retry_state: RetryCallState) -> float:
    """Backoff 1s → 2s → 4s with ±25 % jitter (plan §0.8)."""
    attempt = max(retry_state.attempt_number, 1)
    base = float(min(2 ** (attempt - 1), 4))
    return base * random.uniform(0.75, 1.25)


def build_retrying(attempts: int = 3) -> Retrying:
    """The shared tenacity policy: 3 attempts, retry transient failures only."""
    return Retrying(
        retry=retry_if_exception(is_retryable),
        stop=stop_after_attempt(max(1, attempts)),
        wait=jittered_wait,
        reraise=True,
    )


def normalised_url(url: str) -> str:
    """``path?sorted-query`` without host or scheme — the fixture lookup key."""
    parts = urlsplit(url)
    query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))
    return f"{parts.path}?{query}" if query else parts.path


class HttpJsonTransport:
    """Live ``httpx`` transport with the shared retry policy and a hard timeout."""

    def __init__(
        self,
        *,
        timeout_s: float = 30.0,
        attempts: int = 3,
        client: httpx.Client | None = None,
    ) -> None:
        self._timeout_s = timeout_s
        self._attempts = max(1, attempts)
        self._client = client
        self._retrying = build_retrying(self._attempts)

    def _fetch(self, url: str, headers: Mapping[str, str]) -> object:
        if self._client is not None:
            response = self._request(self._client, url, headers)
        else:
            with httpx.Client(timeout=self._timeout_s) as client:
                response = self._request(client, url, headers)
        if response.status_code in RETRYABLE_STATUS_CODES or response.status_code >= 500:
            raise AdapterError("http_retryable", f"status {response.status_code}")
        if response.status_code >= 400:
            raise AdapterError("http_client", f"status {response.status_code}")
        try:
            return response.json()
        except ValueError as exc:
            raise AdapterError("invalid_json", f"status {response.status_code}") from exc

    @staticmethod
    def _request(client: httpx.Client, url: str, headers: Mapping[str, str]) -> httpx.Response:
        try:
            return client.get(url, headers=dict(headers))
        except httpx.TransportError as exc:
            # Never include the URL or headers: they can carry credentials.
            raise AdapterError("transport", type(exc).__name__) from exc

    def get_json(self, url: str, *, headers: Mapping[str, str]) -> object:
        """GET ``url`` with retries; raises :class:`AdapterError` once attempts run out."""
        try:
            return self._retrying(self._fetch, url, headers)
        except AdapterError as exc:
            logger.warning(
                "adapter request failed",
                extra={
                    "event": "adapter_error",
                    "error_class": exc.error_class,
                    "url": normalised_url(url),
                },
            )
            raise


class FixtureTransport:
    """Replayable transport: ``(method, path?query)`` → hand-written JSON file.

    Nothing here touches a socket; an unrecorded request raises
    ``AdapterError('fixture_missing')`` so tests fail loudly instead of hitting a vendor.
    """

    def __init__(self, directory: Path, routes: Mapping[str, str]) -> None:
        self._directory = directory
        self._routes = dict(routes)

    def get_json(self, url: str, *, headers: Mapping[str, str]) -> object:
        """Serve the recorded fixture for ``url``."""
        del headers  # fixtures are keyed by method+path only
        key = f"GET {normalised_url(url)}"
        filename = self._routes.get(key)
        if filename is None:
            raise AdapterError("fixture_missing", key)
        path = self._directory / filename
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise AdapterError("fixture_missing", key) from exc
        except ValueError as exc:
            raise AdapterError("invalid_fixture", key) from exc


def as_dict(value: object, *, context: str) -> dict[str, object]:
    """Narrow a parsed JSON value to an object mapping."""
    if not isinstance(value, dict):
        raise AdapterError("invalid_payload", f"{context}: expected a JSON object")
    return cast("dict[str, object]", value)


def as_list(value: object, *, context: str) -> list[object]:
    """Narrow a parsed JSON value to an array."""
    if not isinstance(value, list):
        raise AdapterError("invalid_payload", f"{context}: expected a JSON array")
    return cast("list[object]", value)


def as_str(value: object) -> str | None:
    """The value when it is a string, else ``None``."""
    return value if isinstance(value, str) else None


def as_int(value: object) -> int | None:
    """The value as an integer (ints and integer strings), else ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def as_bool(value: object, *, default: bool = False) -> bool:
    """The value as a boolean (JSON bools, 0/1 digits), else ``default``."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    return default


def mandatory_str(value: object, *, context: str) -> str:
    """A string field that must be present and non-empty."""
    text = as_str(value)
    if text is None or not text:
        raise AdapterError("invalid_payload", f"{context}: missing string field")
    return text


def mandatory_int(value: object, *, context: str) -> int:
    """An integer field that must be present."""
    number = as_int(value)
    if number is None:
        raise AdapterError("invalid_payload", f"{context}: missing integer field")
    return number


def sleep_seconds(seconds: float) -> None:
    """Indirection so adapters can be tested without real delays."""
    if seconds > 0:
        time.sleep(seconds)


TransportFactory = Callable[[], JsonTransport]
