"""FastAPI application factory.

The lifespan loads settings, configures JSON logging, migrates the database, cleans up
partial files left by a previous run and resolves the yt-dlp binary.  Everything a later
milestone adds hangs off this factory.
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request

from vibarr import __version__, db, storage
from vibarr.api import deps, metrics
from vibarr.config import Settings, load_settings, startup_warnings
from vibarr.log import bind_role, configure_logging

logger = logging.getLogger("vibarr.api")


def _ytdlp_version(settings: Settings) -> str:
    """The resolved yt-dlp binary's version, or ``"missing"``."""
    binary = settings.ytdlp_resolved
    if binary is None:
        return "missing"
    try:
        completed = subprocess.run(
            [str(binary), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "missing"
    output = completed.stdout.strip()
    if completed.returncode != 0 or not output:
        return "missing"
    return output.splitlines()[0].strip()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the application.  Tests pass an explicit ``Settings``; the container uses env."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        runtime = settings if settings is not None else load_settings()
        configure_logging(runtime)
        bind_role("api")
        runtime.config_dir.mkdir(parents=True, exist_ok=True)

        for warning in startup_warnings(runtime):
            logger.warning(warning, extra={"event": "config_warning"})
        if not runtime.api_key:
            logger.error(
                "VIBARR_API_KEY is empty: protected API routes answer 503",
                extra={"event": "config_error"},
            )

        applied = db.migrate(runtime.db_path)
        conn = db.connect(runtime.db_path)
        removals = storage.cleanup_partial_files(runtime, conn)
        ytdlp_version = _ytdlp_version(runtime)

        app.state.settings = runtime
        app.state.db = conn
        app.state.ytdlp_version = ytdlp_version
        logger.info(
            "startup complete",
            extra={
                "event": "startup",
                "migrations_applied": applied,
                "partial_files_removed": len(removals),
                "ytdlp": ytdlp_version,
            },
        )
        try:
            yield
        finally:
            conn.close()

    app = FastAPI(title="Vibarr", version=__version__, lifespan=lifespan)
    app.include_router(metrics.router)

    @app.get("/api/health")
    async def health(request: Request) -> dict[str, str]:
        """Liveness/readiness for the container healthcheck.  Auth-exempt, leaks nothing."""
        conn = deps.get_db(request)
        ytdlp_version = getattr(request.app.state, "ytdlp_version", "missing")
        return {
            "status": "ok",
            "version": __version__,
            "db": "ok" if db.healthy(conn) else "error",
            "ytdlp": str(ytdlp_version),
        }

    return app
