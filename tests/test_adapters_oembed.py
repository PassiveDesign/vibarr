"""oEmbed title probe: exact request, browser UA, bounded retries, cached-safe failures."""

from __future__ import annotations

import logging
from collections.abc import Callable

import httpx
import pytest
import tenacity

from vibarr.adapters.base import HttpJsonTransport
from vibarr.adapters.oembed import (
    BROWSER_USER_AGENT,
    PROBE_ATTEMPTS,
    OEmbedProber,
    build_prober,
)
from vibarr.config import load_settings

PROBE_URL = (
    "https://www.youtube.com/oembed?format=json&url="
    "https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3Daaaaaaaaaa1"
)


def _prober(
    handler: Callable[[httpx.Request], httpx.Response],
) -> tuple[OEmbedProber, httpx.Client]:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    transport = HttpJsonTransport(client=client, attempts=PROBE_ATTEMPTS)
    return OEmbedProber(transport=transport), client


def test_probe_parses_the_title_from_oembed_json() -> None:
    seen: list[httpx.Request] = []
    payload = {"title": "Band Two - Song Title (Official Music Video)"}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=payload)

    prober, client = _prober(handler)
    try:
        assert prober.probe_title("aaaaaaaaaa1") == "Band Two - Song Title (Official Music Video)"
    finally:
        client.close()
    assert len(seen) == 1
    assert str(seen[0].url) == PROBE_URL
    assert seen[0].headers["User-Agent"] == BROWSER_USER_AGENT
    assert not seen[0].headers["User-Agent"].startswith("Vibarr/")


def test_probe_retries_once_on_a_retryable_failure_then_returns_none(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(tenacity.nap, "sleep", lambda _seconds: None)
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        calls.append(1)
        return httpx.Response(503)

    prober, client = _prober(handler)
    try:
        with caplog.at_level(logging.WARNING):
            assert prober.probe_title("aaaaaaaaaa1") is None
    finally:
        client.close()
    assert len(calls) == 2
    assert any(getattr(record, "event", None) == "probe_failed" for record in caplog.records)


def test_probe_returns_none_for_a_client_error_and_bad_payload_without_retrying() -> None:
    calls: list[int] = []

    def client_error(request: httpx.Request) -> httpx.Response:
        del request
        calls.append(1)
        return httpx.Response(400)

    prober, client = _prober(client_error)
    try:
        assert prober.probe_title("aaaaaaaaaa1") is None
    finally:
        client.close()
    assert len(calls) == 1

    def check_payload(payload: dict[str, object]) -> None:
        bad_calls: list[int] = []

        def bad(request: httpx.Request) -> httpx.Response:
            del request
            bad_calls.append(1)
            return httpx.Response(200, json=payload)

        bad_prober, bad_client = _prober(bad)
        try:
            assert bad_prober.probe_title("aaaaaaaaaa1") is None
        finally:
            bad_client.close()
        assert len(bad_calls) == 1

    for payload in ({"title": ""}, {}, {"title": 5}):
        check_payload(payload)


def test_build_prober_uses_two_attempts_and_the_configured_timeout() -> None:
    default = build_prober(load_settings({}))
    assert default.attempts == 2
    assert default.timeout_s == 5.0
    assert isinstance(default.transport, HttpJsonTransport)
    configured = build_prober(load_settings({"VIBARR_PROBE_TIMEOUT_S": "3"}))
    assert configured.timeout_s == 3.0
    assert configured.attempts == 2
    assert isinstance(configured.transport, HttpJsonTransport)
