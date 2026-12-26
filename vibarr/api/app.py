"""FastAPI application factory.

The lifespan loads settings, configures JSON logging, migrates the database, cleans up
partial files left by a previous run, resolves the yt-dlp binary and (outside tests)
re-queues orphaned jobs, starts the job worker and registers the six-hour refresh.
Everything a later milestone adds hangs off this factory.
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint

from vibarr import __version__, db, download, storage
from vibarr.api import (
    deps,
    metrics,
    routes_artists,
    routes_library,
    routes_mcp,
    routes_plex,
    routes_queue,
    routes_settings,
    routes_videos,
)
from vibarr.config import Settings, load_settings, startup_warnings
from vibarr.log import bind_role, configure_logging
from vibarr.runtime_settings import SettingsStore
from vibarr.scheduler import ArtistRefreshScheduler, NightlySweepScheduler, refresh_configured
from vibarr.ui import routes as ui_routes
from vibarr.worker import Worker, requeue_running

logger = logging.getLogger("vibarr.api")

_STATIC_DIR = Path(ui_routes.__file__).parent / "static"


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


async def _deny_framing(request: Request, call_next: RequestResponseEndpoint) -> Response:
    """A framed UI page would submit same-origin forms, so UI responses refuse framing."""
    response = await call_next(request)
    if request.url.path.startswith("/ui"):
        response.headers["X-Frame-Options"] = "DENY"
    return response


def create_app(settings: Settings | None = None, *, enable_background: bool = False) -> FastAPI:
    """Build the application.

    Tests pass an explicit ``Settings`` and leave background services off; ``cli serve``
    passes ``enable_background=True`` so the worker and the six-hour refresh run in the
    container.
    """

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
                "VIBARR_API_KEY is empty: protected API routes answer 503 "
                "and the MCP endpoint is off",
                extra={"event": "config_error"},
            )

        applied = db.migrate(runtime.db_path)
        conn = db.connect(runtime.db_path)
        store = SettingsStore(runtime, conn)
        runtime = store.current()
        app.state.settings_store = store

        def publish(changed: Settings) -> None:
            app.state.settings = changed

        store.subscribe(publish)
        removals = storage.cleanup_partial_files(runtime, conn)
        ytdlp_version = _ytdlp_version(runtime)

        app.state.settings = runtime
        # Startup tasks and /api/health only; requests open their own (deps.get_db).
        app.state.db = conn
        app.state.ytdlp_version = ytdlp_version

        scheduler: ArtistRefreshScheduler | None = None
        sweep_scheduler: NightlySweepScheduler | None = None
        worker_thread: Worker | None = None
        download_pool: download.DownloadPool | None = None
        if enable_background:
            requeued = requeue_running(conn)
            worker_thread = Worker(runtime, current=store.current)
            worker_thread.start()
            download_pool = download.DownloadPool(runtime, current=store.current)
            download_pool.start()
            sweep_scheduler = NightlySweepScheduler(runtime)
            sweep_scheduler.start()
            store.subscribe(sweep_scheduler.apply)
            if refresh_configured(runtime):
                scheduler = ArtistRefreshScheduler(runtime)
                scheduler.start()
            else:
                logger.info(
                    "artist refresh not scheduled: no artist source configured",
                    extra={"event": "scheduler_disabled", "requeued_jobs": requeued},
                )

        manager = routes_mcp.new_session_manager(store) if runtime.api_key else None
        app.state.mcp_manager = manager

        logger.info(
            "startup complete",
            extra={
                "event": "startup",
                "migrations_applied": applied,
                "partial_files_removed": len(removals),
                "ytdlp": ytdlp_version,
                "worker": worker_thread is not None,
                "download_pool": download_pool is not None,
                "scheduler": scheduler is not None,
                "mcp": manager is not None,
            },
        )
        try:
            async with AsyncExitStack() as stack:
                if manager is not None:
                    await stack.enter_async_context(manager.run())
                yield
        finally:
            if scheduler is not None:
                scheduler.shutdown()
            if sweep_scheduler is not None:
                sweep_scheduler.shutdown()
            if download_pool is not None:
                download_pool.stop()
            if worker_thread is not None:
                worker_thread.stop()
            conn.close()

    app = FastAPI(
        title="Vibarr",
        version=__version__,
        lifespan=lifespan,
        dependencies=[Depends(deps.request_db)],
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(BaseHTTPMiddleware, dispatch=_deny_framing)
    app.include_router(metrics.router)
    app.include_router(routes_artists.router)
    app.include_router(routes_library.router)
    app.include_router(routes_videos.router)
    app.include_router(routes_queue.router)
    app.include_router(routes_plex.router)
    app.include_router(routes_settings.router)
    app.include_router(routes_mcp.router)
    app.include_router(ui_routes.router)
    app.include_router(ui_routes.redirect_router)
    app.mount("/ui/static", StaticFiles(directory=_STATIC_DIR), name="ui-static")

    @app.get("/api/health")
    async def health(request: Request) -> dict[str, str]:
        """Liveness/readiness for the container healthcheck.  Auth-exempt, leaks nothing."""
        ytdlp_version = getattr(request.app.state, "ytdlp_version", "missing")
        return {
            "status": "ok",
            "version": __version__,
            "db": "ok" if db.healthy(request.app.state.db) else "error",
            "ytdlp": str(ytdlp_version),
        }

    return app
