"""yt-dlp as a managed subprocess (plan §0.8 adapter contract, §M3.1/§M3.3).

The binary is pinned per release (``2026.12.06`` in the image) and *resolved* per §0.8:
``<config>/tools/bin/yt-dlp`` when ``upgrade-ytdlp`` installed one, else ``VIBARR_YTDLP_BIN``
on ``PATH``.  Every download records the binary's ``--version`` output on the video row, so a
behaviour change is always attributable to a toolchain change.

Two things live here and nowhere else:

* **the runner** — one injectable ``(argv, timeout) -> ProcessOutcome`` callable, which unit
  tests replace with a hand-written stub binary so no test ever touches the network;
* **the cookies copy** — yt-dlp *writes back* the Netscape jar it is given (findings §1), so
  the operator's read-only ``cookies.txt`` is copied to ``<config>/cookies/session.txt``
  (mode 0600) and only the copy is passed to ``--cookies``.  Neither path is ever logged.

Retry policy is the shared one (§0.8): three attempts, 1 s → 2 s → 4 s ±25 % jitter, and only
for *transient* failures (a timeout, a spawn error).  A non-zero exit is **not** retried here:
its stderr decides the failure class, and ``bot_check`` must surface immediately.
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from vibarr.adapters.base import AdapterError, build_retrying
from vibarr.config import Settings

logger = logging.getLogger("vibarr.adapters.ytdlp")

#: Timeouts from the plan's adapter table (§0.8).
METADATA_TIMEOUT_S: Final[float] = 60.0
DOWNLOAD_TIMEOUT_S: Final[float] = 900.0

#: How many trailing bytes of a failed run are kept for classification and the job log.
TAIL_CHARS: Final[int] = 4000


@dataclass(frozen=True, slots=True)
class ProcessOutcome:
    """Result of one subprocess run.  ``tail`` is the combined output, truncated."""

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False

    @property
    def tail(self) -> str:
        """Last :data:`TAIL_CHARS` of stdout+stderr — the text failure classes match on."""
        combined = f"{self.stdout}\n{self.stderr}".strip()
        return combined[-TAIL_CHARS:]


Runner = Callable[[Sequence[str], float], ProcessOutcome]

#: Live child processes, keyed by the ``job_id`` bound to the calling context.  Used by
#: ``POST /api/queue/{id}/cancel`` and by the SIGTERM drain to stop a running download.
_ACTIVE: dict[str, subprocess.Popen[str]] = {}
_ACTIVE_LOCK = threading.Lock()


def _job_key() -> str:
    from vibarr.log import current_job_id

    return current_job_id()


def default_runner(argv: Sequence[str], timeout_s: float) -> ProcessOutcome:
    """Run ``argv`` capturing output; a timeout is reported, never raised.

    The child is registered while it runs so a cancel or a SIGTERM drain can terminate it;
    terminating leaves the ``.part`` file in staging for the next attempt to resume.
    """
    try:
        process: subprocess.Popen[str] = subprocess.Popen(  # noqa: S603 - argv built locally
            list(argv),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except OSError as exc:
        return ProcessOutcome(returncode=-1, stdout="", stderr=type(exc).__name__)
    key = _job_key()
    with _ACTIVE_LOCK:
        _ACTIVE[key] = process
    try:
        stdout, stderr = process.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        return ProcessOutcome(returncode=-1, stdout="", stderr="timeout", timed_out=True)
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE.pop(key, None)
    return ProcessOutcome(
        returncode=process.returncode,
        stdout=stdout or "",
        stderr=stderr or "",
    )


def terminate_active(job_id: str) -> bool:
    """Terminate the child process of one job; returns whether anything was signalled."""
    with _ACTIVE_LOCK:
        process = _ACTIVE.get(job_id)
    if process is None or process.poll() is not None:
        return False
    process.send_signal(signal.SIGTERM)
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
    return True


def terminate_all() -> int:
    """Terminate every live child (SIGTERM drain timeout and process shutdown)."""
    with _ACTIVE_LOCK:
        keys = list(_ACTIVE)
    return sum(1 for key in keys if terminate_active(key))


def cookies_session_copy(settings: Settings) -> Path | None:
    """Copy the operator's cookies file to a writable 0600 session jar.

    Returns ``None`` when no cookies file is configured or it cannot be read.  The source and
    destination paths are deliberately absent from every log line: they are not secrets by
    value, but they are operator-local paths the public repo must never echo.
    """
    source = settings.cookies_file
    if source is None:
        return None
    target = settings.config_dir / "cookies" / "session.txt"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with source.open("rb") as reader, target.open("wb") as writer:
            shutil.copyfileobj(reader, writer)
        os.chmod(target, 0o600)
    except OSError:
        logger.warning(
            "cookies file configured but unreadable; downloading without cookies",
            extra={"event": "cookies_unreadable"},
        )
        return None
    return target


class YtDlpAdapter:
    """The one place the application talks to the yt-dlp binary."""

    def __init__(
        self,
        settings: Settings,
        *,
        runner: Runner | None = None,
        attempts: int = 3,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._runner: Runner = runner if runner is not None else default_runner
        self._attempts = max(1, attempts)
        self._clock = clock
        self._version: str | None = None

    @property
    def binary(self) -> Path | None:
        """The resolved binary path (§0.8), or ``None`` when yt-dlp is not installed."""
        return self._settings.ytdlp_resolved

    def version(self) -> str:
        """The binary's ``--version`` output, cached; ``"missing"`` when unavailable."""
        if self._version is not None:
            return self._version
        binary = self.binary
        if binary is None:
            self._version = "missing"
            return self._version
        outcome = self._runner([str(binary), "--version"], METADATA_TIMEOUT_S)
        output = outcome.stdout.strip().splitlines()
        self._version = output[0].strip() if outcome.returncode == 0 and output else "missing"
        return self._version

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_s: float = DOWNLOAD_TIMEOUT_S,
        retry: bool = True,
    ) -> ProcessOutcome:
        """Run one command against the binary, retrying transient failures only."""

        def attempt() -> ProcessOutcome:
            if self.binary is None:
                raise AdapterError("binary_missing", "yt-dlp is not installed")
            outcome = self._runner(argv, timeout_s)
            if outcome.timed_out:
                raise AdapterError("transport", "yt-dlp timed out")
            return outcome

        if not retry:
            try:
                return attempt()
            except AdapterError as exc:
                if exc.error_class == "binary_missing":
                    raise
                return ProcessOutcome(returncode=-1, stdout="", stderr=str(exc), timed_out=True)
        try:
            return build_retrying(self._attempts)(attempt)
        except AdapterError as exc:
            logger.warning(
                "yt-dlp invocation failed",
                extra={"event": "ytdlp_error", "error_class": exc.error_class},
            )
            raise
