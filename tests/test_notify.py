"""Notifications: exactly four kinds, disabled by default, debounced, never leak a secret."""

from __future__ import annotations

import io
import logging
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from m3_fixtures import connect, m3_settings, seed_library

from vibarr import notify
from vibarr.config import Settings
from vibarr.log import configure_logging

NOTIFY_URL = "http://notify.example.test/vibarr-topic"


class RecordingNotifier:
    """Records every POST it is asked to make."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.posts: list[tuple[str, str, dict[str, str]]] = []

    def post(self, url: str, *, body: str, headers: Mapping[str, str]) -> int:
        self.posts.append((url, body, dict(headers)))
        return self.status


class ExplodingNotifier:
    """Raises on every call — a notification must never break a sweep."""

    def post(self, url: str, *, body: str, headers: Mapping[str, str]) -> int:
        raise RuntimeError("transport down")


@pytest.fixture
def notify_settings(tmp_path: Path) -> Settings:
    return m3_settings(tmp_path, VIBARR_NOTIFY_URL=NOTIFY_URL, VIBARR_DISK_WARN_PCT="0")


@pytest.fixture
def conn(notify_settings: Settings) -> sqlite3.Connection:
    connection = connect(notify_settings)
    seed_library(connection, notify_settings)
    yield connection
    connection.close()


def test_exactly_four_kinds() -> None:
    assert notify.KINDS == (
        "batch_finished",
        "artist_first_failure",
        "bot_check_detected",
        "disk_below_threshold",
    )
    assert set(notify.TITLES) == set(notify.KINDS)
    assert set(notify.TAGS) == set(notify.KINDS)


def test_titles_and_tags_are_ascii_headers() -> None:
    """HTTP header values are latin-1: a non-ASCII title breaks the whole notification."""
    for kind in notify.KINDS:
        notify.TITLES[kind].encode("ascii")
        notify.TAGS[kind].encode("ascii")


def test_disabled_by_default(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    recording = RecordingNotifier()
    result = notify.send(settings, "batch_finished", "nothing to say", notifier=recording)
    assert result.sent is False
    assert result.reason == "disabled"
    assert recording.posts == []


def test_send_posts_plain_text_with_ntfy_headers(
    notify_settings: Settings, conn: sqlite3.Connection
) -> None:
    recording = RecordingNotifier()
    result = notify.send(notify_settings, "batch_finished", "1 new, 0 changed", notifier=recording)
    assert result.sent is True
    assert result.status == 200
    url, body, headers = recording.posts[0]
    assert url == NOTIFY_URL
    assert body == "1 new, 0 changed"
    assert headers["Title"] == notify.TITLES["batch_finished"]
    assert headers["Tags"] == notify.TAGS["batch_finished"]
    assert notify.TAGS["bot_check_detected"] == "robot"


def test_no_secret_reaches_the_wire(notify_settings: Settings, conn: sqlite3.Connection) -> None:
    recording = RecordingNotifier()
    notify.after_sweep(
        notify_settings,
        conn,
        notify.SweepFacts(
            new=1, changed=0, failed={"bot_check": 1}, failed_artists={1: "bot_check"}
        ),
        notifier=recording,
    )
    secrets = notify_settings.secret_values()
    assert secrets, "the fixture must configure at least one secret to make this meaningful"
    for url, body, headers in recording.posts:
        for secret in secrets:
            assert secret not in url
            assert secret not in body
            assert secret not in str(headers)


def test_batch_finished_and_one_failure_per_artist(
    notify_settings: Settings, conn: sqlite3.Connection
) -> None:
    recording = RecordingNotifier()
    facts = notify.SweepFacts(
        new=1, changed=0, failed={"geo_blocked": 1}, failed_artists={1: "geo_blocked"}
    )
    first = notify.after_sweep(notify_settings, conn, facts, notifier=recording)
    sent = [result.kind for result in first if result.sent]
    assert sent == ["batch_finished", "artist_first_failure"]
    assert "Artist One: geo_blocked" in recording.posts[1][1]

    # Same artist, same class, inside the window: silence.
    second = notify.after_sweep(notify_settings, conn, facts, notifier=recording)
    assert [result.kind for result in second if result.sent] == ["batch_finished"]

    # A different failure class is a new fact and must reach the operator.
    changed = notify.SweepFacts(failed={"bot_check": 1}, failed_artists={1: "bot_check"})
    third = notify.after_sweep(notify_settings, conn, changed, notifier=recording)
    assert "artist_first_failure" in [result.kind for result in third if result.sent]


def test_bot_check_is_debounced_for_an_hour(
    notify_settings: Settings, conn: sqlite3.Connection
) -> None:
    recording = RecordingNotifier()
    start = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    facts = notify.SweepFacts(new=0, failed={"bot_check": 1}, failed_artists={})
    notify.after_sweep(notify_settings, conn, facts, notifier=recording, clock=lambda: start)
    assert [headers["Title"] for _, _, headers in recording.posts] == [
        notify.TITLES["batch_finished"],
        notify.TITLES["bot_check_detected"],
    ]

    notify.after_sweep(
        notify_settings,
        conn,
        facts,
        notifier=recording,
        clock=lambda: start + timedelta(minutes=10),
    )
    # Only the per-batch summary is repeated; the bot-check warning is still inside its hour.
    assert [headers["Title"] for _, _, headers in recording.posts][-1] == (
        notify.TITLES["batch_finished"]
    )
    assert notify.TITLES["bot_check_detected"] not in [
        headers["Title"] for _, _, headers in recording.posts[2:]
    ]

    notify.after_sweep(
        notify_settings,
        conn,
        facts,
        notifier=recording,
        clock=lambda: start + timedelta(minutes=61),
    )
    assert [headers["Title"] for _, _, headers in recording.posts][-1] == (
        notify.TITLES["bot_check_detected"]
    )


def test_disk_below_threshold_notifies_and_debounces(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    settings = m3_settings(tmp_path, VIBARR_NOTIFY_URL=NOTIFY_URL, VIBARR_DISK_WARN_PCT="100")
    recording = RecordingNotifier()
    facts = notify.SweepFacts()
    start = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    first = notify.after_sweep(settings, conn, facts, notifier=recording, clock=lambda: start)
    disk = [result for result in first if result.kind == "disk_below_threshold"]
    assert disk and disk[0].sent is True

    second = notify.after_sweep(
        settings,
        conn,
        facts,
        notifier=recording,
        clock=lambda: start + timedelta(hours=1),
    )
    disk_again = [result for result in second if result.kind == "disk_below_threshold"]
    assert disk_again and disk_again[0].sent is False
    assert disk_again[0].reason == "debounced"


def test_a_broken_notifier_never_raises(
    notify_settings: Settings, conn: sqlite3.Connection
) -> None:
    results = notify.after_sweep(
        notify_settings,
        conn,
        notify.SweepFacts(new=2),
        notifier=ExplodingNotifier(),
    )
    assert results
    assert all(result.sent is False for result in results)


def test_http_notifier_retries_once_then_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(notify.time, "sleep", lambda _seconds: None)
    statuses = [503, 204]
    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        code = statuses[len(seen)]
        seen.append(code)
        return httpx.Response(code)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = notify.HttpNotifier(client=client)
    assert notifier.post(NOTIFY_URL, body="x", headers={}) == 204
    assert seen == [503, 204]


def test_http_notifier_gives_up_after_one_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notify.time, "sleep", lambda _seconds: None)
    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(503)
        return httpx.Response(503)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = notify.HttpNotifier(client=client)
    assert notifier.post(NOTIFY_URL, body="x", headers={}) == 503
    assert len(seen) == 2


def test_http_notifier_raises_when_the_endpoint_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(notify.time, "sleep", lambda _seconds: None)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = notify.HttpNotifier(client=client)
    with pytest.raises(notify.NotifyError):
        notifier.post(NOTIFY_URL, body="x", headers={})


def test_bot_check_pause_notice_is_sent_once_per_pause(
    notify_settings: Settings, conn: sqlite3.Connection
) -> None:
    recording = RecordingNotifier()
    start = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    notify.queue_paused_by_bot_check(notify_settings, conn, notifier=recording, clock=lambda: start)
    [(_, body, headers)] = recording.posts
    assert headers["Title"] == notify.TITLES["bot_check_detected"]
    assert "paused" in body

    notify.after_sweep(
        notify_settings,
        conn,
        notify.SweepFacts(failed={"bot_check": 1}, failed_artists={}),
        notifier=recording,
        clock=lambda: start + timedelta(minutes=10),
    )
    assert [sent["Title"] for _, _, sent in recording.posts[1:]] == [
        notify.TITLES["batch_finished"]
    ]


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
def test_notify_url_never_reaches_the_log(tmp_path: Path, level: str) -> None:
    settings = m3_settings(tmp_path, VIBARR_NOTIFY_URL=NOTIFY_URL, VIBARR_LOG_LEVEL=level)
    root = logging.getLogger()
    httpx_logger = logging.getLogger("httpx")
    saved = (list(root.handlers), root.level, httpx_logger.level)
    stream = io.StringIO()
    transport = httpx.MockTransport(lambda request: httpx.Response(200))
    try:
        configure_logging(settings, stream=stream)
        with httpx.Client(transport=transport) as client:
            result = notify.send(
                settings,
                "batch_finished",
                "1 new, 0 changed",
                notifier=notify.HttpNotifier(client=client),
            )
    finally:
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])
        httpx_logger.setLevel(saved[2])

    assert result.sent is True
    assert "notify_sent" in stream.getvalue()
    assert "vibarr-topic" not in stream.getvalue()
