"""Structured JSON logs with ``job_id`` binding and secret redaction.

Every record is a single JSON object.  Records carry the current ``job_id`` (``"-"`` when
outside a job), the process role and any structured extras passed via ``extra=``.  The configured
secret values are replaced with ``<redacted>`` in the message (by the filter) and in the extras
and the traceback (by the formatter), before the JSON is encoded, so they never reach a log line.
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TextIO

REDACTED = "<redacted>"

_job_id: ContextVar[str] = ContextVar("vibarr_job_id", default="-")
_role: ContextVar[str] = ContextVar("vibarr_role", default="cli")

_STANDARD_ATTRS: frozenset[str] = frozenset(
    vars(logging.LogRecord("vibarr", logging.INFO, __file__, 0, "", (), None))
) | {"message", "asctime"}


def bind_role(role: str) -> None:
    """Set the process role recorded on every log line (``api``, ``worker``, ``cli``)."""
    _role.set(role)


def current_job_id() -> str:
    """The ``job_id`` bound to the current context, or ``"-"``."""
    return _job_id.get()


@contextmanager
def job_context(job_id: str) -> Iterator[None]:
    """Bind ``job_id`` for every log record emitted inside the block."""
    token = _job_id.set(job_id)
    try:
        yield
    finally:
        _job_id.reset(token)


def redact(text: str, secrets: Iterable[str]) -> str:
    """Replace every non-empty secret value in ``text`` with ``<redacted>``, longest first."""
    for secret in sorted(filter(None, secrets), key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    return text


def _redact_value(value: object, secrets: tuple[str, ...]) -> object:
    """``value`` with secrets removed from every string in it; unknown types become strings."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, dict):
        return {
            redact(key, secrets) if isinstance(key, str) else key: _redact_value(item, secrets)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_value(item, secrets) for item in value]
    return redact(str(value), secrets)


class RedactionFilter(logging.Filter):
    """Rewrites a record's message so configured secrets never leave the process."""

    def __init__(self, secrets: Iterable[str]) -> None:
        super().__init__()
        self._secrets: tuple[str, ...] = tuple(secret for secret in secrets if secret)

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        message = redact(record.getMessage(), self._secrets)
        record.msg = message
        record.args = ()
        return True


class JsonFormatter(logging.Formatter):
    """Render a log record as one JSON object per line."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets: tuple[str, ...] = tuple(secrets)

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            "level": record.levelname,
            "logger": record.name,
            "role": _role.get(),
            "job_id": redact(str(getattr(record, "job_id", _job_id.get())), self._secrets),
            "message": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key in _STANDARD_ATTRS or key in payload:
                continue
            payload[key] = _redact_value(value, self._secrets)
        if record.exc_info is not None:
            payload["exc_info"] = redact(self.formatException(record.exc_info), self._secrets)
        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_logging(settings: object, *, stream: TextIO | None = None) -> logging.Handler:
    """Install the JSON handler (with redaction) on the root logger.

    ``settings`` is a :class:`vibarr.config.Settings`; it is typed as ``object`` here only so
    this module stays importable without a settings instance for unit tests.  The ``httpx``
    logger is held at WARNING or above so request URLs are never logged.
    """
    secret_values: tuple[str, ...] = ()
    if hasattr(settings, "secret_values"):
        secret_values = tuple(settings.secret_values())
    log_level: str = getattr(settings, "log_level", "INFO")

    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.setFormatter(JsonFormatter(secret_values))
    handler.addFilter(RedactionFilter(secret_values))

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(log_level)
    # httpx logs every request URL at INFO, and the notification URL carries a secret topic.
    # ``max`` keeps an ERROR root level from being loosened for this logger.
    logging.getLogger("httpx").setLevel(max(logging.WARNING, root.level))
    return handler
