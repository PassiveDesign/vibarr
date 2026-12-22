"""The four notifications — and only these four (plan §M4.2).

``batch_finished`` · ``artist_first_failure`` · ``bot_check_detected`` ·
``disk_below_threshold``.  A sweep calls :func:`after_sweep` once with its report, which
decides which of the four apply; each is debounced through the ``setting`` table so a stuck
artist or a full disk cannot spam the operator on every run.

Transport: a plain-text ``POST`` to ``VIBARR_NOTIFY_URL`` with ``Title:`` and ``Tags:``
headers, which is what ntfy expects and also what a generic webhook consumer can read
(ASSUMPTIONS #14).  One retry on a transport error or a 5xx.  **Disabled by default** — an
empty ``VIBARR_NOTIFY_URL`` makes every function here a no-op.

Secrets never travel: the URL itself (an ntfy topic is a secret) is never logged, and the
payloads carry counts, an artist name and an error class — nothing else.
"""

from __future__ import annotations

import logging
import shutil
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Literal, Protocol

import httpx

from vibarr.config import Settings
from vibarr.db import read_setting, write_setting

logger = logging.getLogger("vibarr.notify")

NotificationKind = Literal[
    "batch_finished",
    "artist_first_failure",
    "bot_check_detected",
    "disk_below_threshold",
]

#: The complete set — asserted in ``tests/test_notify.py``.
KINDS: Final[tuple[str, ...]] = (
    "batch_finished",
    "artist_first_failure",
    "bot_check_detected",
    "disk_below_threshold",
)

#: Notification title per kind (the ntfy ``Title:`` header).
#: ASCII only — HTTP header values are latin-1, and an em dash would break the request.
TITLES: Final[dict[str, str]] = {
    "batch_finished": "Vibarr: batch finished",
    "artist_first_failure": "Vibarr: artist download failed",
    "bot_check_detected": "Vibarr: YouTube bot check - cookies needed",
    "disk_below_threshold": "Vibarr: disk space low",
}

#: ntfy emoji tags per kind (the ``Tags:`` header, comma separated).
TAGS: Final[dict[str, str]] = {
    "batch_finished": "white_check_mark",
    "artist_first_failure": "warning",
    "bot_check_detected": "robot",
    "disk_below_threshold": "floppy_disk",
}

#: Re-notify windows (seconds) — the guard that keeps repeats off the wire.
BOT_CHECK_TTL_S: Final[int] = 3600
FAILURE_TTL_S: Final[int] = 24 * 60 * 60
DISK_TTL_S: Final[int] = 24 * 60 * 60


class Notifier(Protocol):
    """The one method :func:`send` needs; tests pass a recording fake."""

    def post(self, url: str, *, body: str, headers: Mapping[str, str]) -> int:
        """POST ``body`` and return the response status code."""
        ...


class NotifyError(RuntimeError):
    """A notification could not be delivered; ``reason`` is a short, secret-free label."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


class HttpNotifier:
    """Live ``httpx`` POST with a hard timeout and exactly one retry."""

    def __init__(self, *, timeout_s: float = 10.0, client: httpx.Client | None = None) -> None:
        self._timeout_s = timeout_s
        self._client = client

    def post(self, url: str, *, body: str, headers: Mapping[str, str]) -> int:
        """POST once, retry once on a transport error or a 5xx, then report the status.

        A non-2xx status is *not* raised: :func:`send` records it as an undelivered
        notification.  Only an unreachable endpoint raises :class:`NotifyError`.
        """
        for attempt in range(2):
            try:
                if self._client is not None:
                    response = self._client.post(
                        url, content=body.encode("utf-8"), headers=dict(headers)
                    )
                else:
                    with httpx.Client(timeout=self._timeout_s) as client:
                        response = client.post(
                            url, content=body.encode("utf-8"), headers=dict(headers)
                        )
            except httpx.TransportError as exc:
                logger.warning(
                    "notification transport failed",
                    extra={"event": "notify_failed", "attempt": attempt + 1, "reason": "transport"},
                )
                if attempt:
                    raise NotifyError("transport", type(exc).__name__) from exc
                time.sleep(1)
                continue
            if response.status_code >= 500 and attempt == 0:
                time.sleep(1)
                continue
            return response.status_code
        raise NotifyError("transport", "retries exhausted")


@dataclass(frozen=True, slots=True)
class NotifyResult:
    """What one notification attempt produced."""

    kind: str
    sent: bool
    status: int | None = None
    reason: str | None = None

    def as_dict(self) -> dict[str, object]:
        """JSON-ready shape for logs and the CLI report."""
        return {"kind": self.kind, "sent": self.sent, "status": self.status, "reason": self.reason}


def send(
    settings: Settings,
    kind: NotificationKind,
    body: str,
    *,
    notifier: Notifier | None = None,
) -> NotifyResult:
    """Send one notification, or nothing at all when ``VIBARR_NOTIFY_URL`` is empty."""
    if not settings.notify_url:
        return NotifyResult(kind=kind, sent=False, reason="disabled")
    headers = {
        "Title": TITLES[kind],
        "Tags": TAGS[kind],
        "Content-Type": "text/plain; charset=utf-8",
    }
    client = notifier if notifier is not None else HttpNotifier()
    try:
        status = client.post(settings.notify_url, body=body, headers=headers)
    except NotifyError as exc:
        logger.warning(
            "notification not delivered",
            extra={"event": "notify_failed", "kind": kind, "reason": exc.reason},
        )
        return NotifyResult(kind=kind, sent=False, reason=exc.reason)
    except Exception as exc:  # noqa: BLE001 - a notification must never break a sweep
        logger.warning(
            "notification not delivered",
            extra={"event": "notify_failed", "kind": kind, "reason": type(exc).__name__},
        )
        return NotifyResult(kind=kind, sent=False, reason=type(exc).__name__)
    delivered = 200 <= status < 300
    log = logger.info if delivered else logger.warning
    log(
        "notification sent" if delivered else "notification rejected",
        extra={
            "event": "notify_sent" if delivered else "notify_failed",
            "kind": kind,
            "status": status,
        },
    )
    return NotifyResult(kind=kind, sent=delivered, status=status)


# --------------------------------------------------------------------------- debounce guards


def _now(clock: Callable[[], datetime] | None = None) -> datetime:
    return datetime.now(UTC) if clock is None else clock()


def _recent(conn: sqlite3.Connection, key: str, *, window_s: int, now: datetime) -> bool:
    raw = read_setting(conn, key)
    if not isinstance(raw, str):
        return False
    try:
        seen = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return False
    return now - seen < timedelta(seconds=max(0, window_s))


def _remember(conn: sqlite3.Connection, key: str, value: str) -> None:
    write_setting(conn, key, value)


# --------------------------------------------------------------------------- the sweep hook


@dataclass(frozen=True, slots=True)
class SweepFacts:
    """The slice of a sweep report the notifications need (avoids a circular import)."""

    new: int = 0
    changed: int = 0
    failed: Mapping[str, int] | None = None
    failed_artists: Mapping[int, str] | None = None
    paused: bool = False
    rate_limited: bool = False


def free_percent(path: Path) -> float | None:
    """Free space on the filesystem holding ``path`` as a percentage, or ``None``.

    Walks up to the nearest existing directory: the music-video tree may not exist before
    the first placement, and the interesting filesystem is still the one it will live on.
    """
    candidate = path
    for _ in range(8):
        try:
            usage = shutil.disk_usage(candidate)
        except OSError:
            if candidate.parent == candidate:
                return None
            candidate = candidate.parent
            continue
        if usage.total <= 0:
            return None
        return 100.0 * usage.free / usage.total
    return None


def after_sweep(
    settings: Settings,
    conn: sqlite3.Connection,
    facts: SweepFacts,
    *,
    notifier: Notifier | None = None,
    clock: Callable[[], datetime] | None = None,
) -> tuple[NotifyResult, ...]:
    """Emit the notifications a finished sweep earns — at most one per kind per run."""
    results: list[NotifyResult] = []
    now = _now(clock)
    failed = dict(facts.failed or {})
    failed_artists = dict(facts.failed_artists or {})

    results.append(_disk_notification(settings, conn, notifier, now))

    if facts.new or facts.changed or failed:
        body = (
            f"{facts.new} new, {facts.changed} changed"
            + (f", {sum(failed.values())} failed" if failed else "")
            + (" (paused)" if facts.paused else "")
            + (" (rate limited)" if facts.rate_limited else "")
        )
        results.append(send(settings, "batch_finished", body, notifier=notifier))

    for artist_id, error_class in sorted(failed_artists.items()):
        if _recent(conn, f"notify.artist_failure.{artist_id}", window_s=FAILURE_TTL_S, now=now):
            previous = read_setting(conn, f"notify.artist_failure.{artist_id}.class")
            if previous == error_class:
                continue
        name = _artist_name(conn, artist_id)
        results.append(
            send(
                settings,
                "artist_first_failure",
                f"{name}: {error_class}",
                notifier=notifier,
            )
        )
        _remember(conn, f"notify.artist_failure.{artist_id}", _stamp(now))
        _remember(conn, f"notify.artist_failure.{artist_id}.class", error_class)

    if "bot_check" in failed and not _recent(
        conn, "notify.bot_check", window_s=BOT_CHECK_TTL_S, now=now
    ):
        results.append(
            send(
                settings,
                "bot_check_detected",
                "YouTube asked for a bot check — mount a cookies file and retry",
                notifier=notifier,
            )
        )
        _remember(conn, "notify.bot_check", _stamp(now))

    conn.commit()
    return tuple(results)


def queue_paused_by_bot_check(
    settings: Settings,
    conn: sqlite3.Connection,
    *,
    notifier: Notifier | None = None,
    clock: Callable[[], datetime] | None = None,
) -> NotifyResult:
    """Tell the operator that a bot check paused the queue.

    Not debounced, because the queue pauses only once until someone resumes it.  It starts
    the bot-check window, so a CLI sweep does not repeat it in :func:`after_sweep`.
    """
    result = send(
        settings,
        "bot_check_detected",
        "YouTube asked for a bot check, so the download queue is paused. Fix access "
        "(cookies or a PO token provider), resume the queue, then retry the failed video",
        notifier=notifier,
    )
    _remember(conn, "notify.bot_check", _stamp(_now(clock)))
    return result


def _disk_notification(
    settings: Settings,
    conn: sqlite3.Connection,
    notifier: Notifier | None,
    now: datetime,
) -> NotifyResult:
    percent = free_percent(settings.musicvideos_dir)
    if percent is None or percent >= float(settings.disk_warn_pct):
        return NotifyResult(kind="disk_below_threshold", sent=False, reason="ok")
    if _recent(conn, "notify.disk", window_s=DISK_TTL_S, now=now):
        return NotifyResult(kind="disk_below_threshold", sent=False, reason="debounced")
    result = send(
        settings,
        "disk_below_threshold",
        f"{percent:.1f}% free on the music-video share (warning below {settings.disk_warn_pct}%)",
        notifier=notifier,
    )
    _remember(conn, "notify.disk", _stamp(now))
    return result


def _artist_name(conn: sqlite3.Connection, artist_id: int) -> str:
    row = conn.execute("SELECT name FROM artist WHERE id = ?", (artist_id,)).fetchone()
    return str(row["name"]) if row is not None else f"artist {artist_id}"


def _stamp(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
