"""Shared API dependencies: settings, database connection and the ``X-Api-Key`` guard."""

from __future__ import annotations

import logging
import secrets
import sqlite3
from collections.abc import AsyncIterator

from fastapi import Header, HTTPException, Request, status

from vibarr import db
from vibarr.config import Settings
from vibarr.runtime_settings import SettingsStore

logger = logging.getLogger("vibarr.api.auth")


def get_settings(request: Request) -> Settings:
    """The validated settings stored on application state by the lifespan."""
    settings = getattr(request.app.state, "settings", None)
    if not isinstance(settings, Settings):
        raise RuntimeError("application state is not initialised")
    return settings


def get_store(request: Request) -> SettingsStore:
    """The settings store the lifespan created."""
    store = getattr(request.app.state, "settings_store", None)
    if not isinstance(store, SettingsStore):
        raise RuntimeError("application state is not initialised")
    return store


async def request_db(request: Request) -> AsyncIterator[None]:
    """App-wide dependency: close the connection :func:`get_db` opened for this request."""
    request.state.db = None
    try:
        yield
    finally:
        conn: sqlite3.Connection | None = request.state.db
        if conn is not None:
            conn.close()


def get_db(request: Request) -> sqlite3.Connection:
    """This request's own connection, opened on first use."""
    if not hasattr(request.state, "db"):
        raise RuntimeError("database connection is not initialised")
    conn: sqlite3.Connection | None = request.state.db
    if conn is None:
        conn = db.connect(get_settings(request).db_path)
        request.state.db = conn
    return conn


async def require_api_key(request: Request, x_api_key: str | None = Header(default=None)) -> None:
    """Enforce ``X-Api-Key`` on every protected route (``/api/health`` is exempt)."""
    settings = get_settings(request)
    if not settings.api_key:
        logger.error("VIBARR_API_KEY is empty: protected requests cannot be authenticated")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="VIBARR_API_KEY is not configured",
        )
    if x_api_key is None or not secrets.compare_digest(x_api_key, settings.api_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="missing or invalid X-Api-Key",
        )
