"""Shared API dependencies: settings, database connection and the ``X-Api-Key`` guard."""

from __future__ import annotations

import logging
import secrets
import sqlite3

from fastapi import Header, HTTPException, Request, status

from vibarr.config import Settings

logger = logging.getLogger("vibarr.api.auth")


def get_settings(request: Request) -> Settings:
    """The validated settings stored on application state by the lifespan."""
    settings = getattr(request.app.state, "settings", None)
    if not isinstance(settings, Settings):
        raise RuntimeError("application state is not initialised")
    return settings


def get_db(request: Request) -> sqlite3.Connection:
    """The read connection stored on application state by the lifespan."""
    conn = getattr(request.app.state, "db", None)
    if not isinstance(conn, sqlite3.Connection):
        raise RuntimeError("database connection is not initialised")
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
