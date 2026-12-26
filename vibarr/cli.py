"""Command line entry point: ``python -m vibarr.cli <command>``.

Every subcommand registered in :func:`_build_parser` is implemented.  :func:`main` returns the
command's exit code; argparse itself exits 2 on a usage error such as an unknown command.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import uvicorn

from vibarr import (
    __version__,
    channels,
    db,
    discovery,
    download,
    nfo,
    reclassify,
    rename,
    runtime_settings,
    sync,
    upgrade,
    worker,
)
from vibarr.adapters import oembed
from vibarr.adapters.base import HttpJsonTransport
from vibarr.adapters.musicbrainz import MusicBrainzAdapter
from vibarr.api.app import create_app
from vibarr.config import Settings, load_settings
from vibarr.log import bind_role, configure_logging, job_context
from vibarr.models import JobType

logger = logging.getLogger("vibarr.cli")

_IMPLEMENTED_IN: dict[str, str] = {}

CliResult = Mapping[str, object]


def drop_privileges(puid: int, pgid: int) -> bool:
    """Drop to ``puid:pgid`` when started as root; a no-op for an already non-root process."""
    if os.geteuid() != 0:
        return False
    os.setgroups([])
    os.setgid(pgid)
    os.setuid(puid)
    return True


def chown_config_dir(path: Path, puid: int, pgid: int) -> bool:
    """Give the dropped user ownership of the appdata directory (``/config`` only).

    The music and music-videos trees are never chowned — they are the operator's library.
    A symlink inside the directory changes owner itself; its target is left alone.
    """
    if os.geteuid() != 0:
        return False
    if not path.exists():
        return False
    for root, dirs, files in os.walk(path.resolve()):
        os.chown(root, puid, pgid, follow_symlinks=False)
        for name in (*dirs, *files):
            os.chown(os.path.join(root, name), puid, pgid, follow_symlinks=False)
    return True


def _on_shutdown_signal(signum: int, _frame: object) -> None:
    """Exit 0 after the drain: uvicorn re-raises the captured signal once it has shut down.

    uvicorn installs its own SIGTERM/SIGINT handlers while it serves (draining requests and
    the lifespan shutdown, which stops the download pool within ``VIBARR_DRAIN_TIMEOUT_S``),
    then restores the previous handlers and re-raises the captured signal.  Re-raising hits
    *this* handler, so the container sees the plan's ``exit 0`` instead of 128+signal; an
    early signal (before uvicorn took over) also stops the process, with nothing to drain.
    """
    logger.info("shutdown signal received", extra={"event": "shutdown_signal", "signal": signum})
    raise SystemExit(0)


def _serve(settings: Settings) -> int:
    settings.config_dir.mkdir(parents=True, exist_ok=True)
    chown_config_dir(settings.config_dir, settings.puid, settings.pgid)
    drop_privileges(settings.puid, settings.pgid)
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, _on_shutdown_signal)
    # uvicorn installs SIGTERM/SIGINT handlers and drains in-flight requests before exiting.
    uvicorn.run(
        create_app(settings, enable_background=True),
        host="0.0.0.0",  # noqa: S104 - the container is the network boundary
        port=settings.port,
        log_config=None,
        access_log=False,
    )
    return 0


def run_cli_job(
    settings: Settings, job_type: JobType, body: Callable[[sqlite3.Connection], CliResult]
) -> int:
    """Run one job from the CLI with a real ``job`` row and ``job_id``-bound logs."""
    settings.config_dir.mkdir(parents=True, exist_ok=True)
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    try:
        job_id = worker.enqueue(conn, job_type)
        conn.execute(
            "UPDATE job SET state = 'running', attempts = 1, updated_at = ? WHERE id = ?",
            (worker.now_iso(), job_id),
        )
        with job_context(str(job_id)):
            try:
                result = body(conn)
            except Exception as exc:  # noqa: BLE001 - surface every failure as a job state
                state = worker.fail_job(conn, job_id, f"{type(exc).__name__}: {exc}")
                logger.exception("cli job failed", extra={"event": "job_failed", "state": state})
                print(
                    json.dumps(
                        {"job_id": job_id, "state": state, "error": type(exc).__name__},
                        ensure_ascii=False,
                    ),
                    file=sys.stderr,
                )
                return 1
            worker.complete_job(conn, job_id)
            print(
                json.dumps(
                    {"job_id": job_id, "state": "done", **result},
                    ensure_ascii=False,
                )
            )
            return 0
    finally:
        conn.close()


def _sync_artists(settings: Settings) -> int:
    def body(conn: sqlite3.Connection) -> CliResult:
        lidarr = sync.build_lidarr(settings)
        plex = sync.build_plex(settings)
        if lidarr is None and plex is None:
            raise RuntimeError("no artist source configured (VIBARR_LIDARR_* / VIBARR_PLEX_*)")
        report = sync.sync_all(
            settings, conn, lidarr=lidarr, plex=plex, prober=sync.rule_prober(settings)
        )
        return report.as_dict()

    return run_cli_job(settings, "sync_artists", body)


def _resolve_channels(settings: Settings) -> int:
    def body(conn: sqlite3.Connection) -> CliResult:
        lidarr = (
            sync.build_lidarr(settings) if settings.artist_source in {"lidarr", "both"} else None
        )
        links = sync.lidarr_link_index(lidarr) if lidarr is not None else {}
        report = channels.resolve_all(
            settings,
            conn,
            links_by_artist=links,
            mb_adapter=MusicBrainzAdapter(HttpJsonTransport(timeout_s=30.0)),
            probe=channels.build_probe(settings),
        )
        return report.as_dict()

    return run_cli_job(settings, "resolve_channels", body)


def _discover(settings: Settings, artist_ids: Sequence[int], limit: int | None) -> int:
    def body(conn: sqlite3.Connection) -> CliResult:
        selected = list(artist_ids) or list(discovery.eligible_artist_ids(conn))
        if limit is not None:
            selected = selected[:limit]
        return discovery.discover_artists(settings, conn, selected).as_dict()

    return run_cli_job(settings, "discover", body)


def _sweep(settings: Settings, artist_ids: Sequence[int], limit: int | None) -> int:
    """Download every approved video that is not placed yet (the nightly sweep's body)."""

    def body(conn: sqlite3.Connection) -> CliResult:
        report = download.sweep(settings, conn, artist_ids=list(artist_ids) or None, limit=limit)
        print(report.line())
        return report.as_dict()

    return run_cli_job(settings, "download", body)


def _resume(settings: Settings) -> int:
    """Clear the pause flag (set by the operator or by a bot check); no job row."""
    settings.config_dir.mkdir(parents=True, exist_ok=True)
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    try:
        download.resume_queue(conn, actor="cli")
    finally:
        conn.close()
    print(json.dumps({"paused": False}))
    return 0


def _upgrade_ytdlp(settings: Settings, version: str | None) -> int:
    """Install (or upgrade) yt-dlp under ``<config>/tools`` — never into the image."""
    target = settings.config_dir / "tools"
    target.mkdir(parents=True, exist_ok=True)
    spec = f"yt-dlp=={version}" if version else "yt-dlp"
    python = target / "bin" / "python"
    if not python.exists():
        _run([sys.executable, "-m", "venv", str(target)], timeout=120.0)
    _run(
        [str(python), "-m", "pip", "install", "--upgrade", "--no-cache-dir", spec],
        timeout=600.0,
    )
    binary = target / "bin" / "yt-dlp"
    resolved = settings.ytdlp_resolved
    print(
        json.dumps(
            {
                "installed": spec,
                "binary": str(binary),
                "resolved": str(resolved) if resolved is not None else "missing",
            },
            ensure_ascii=False,
        )
    )
    return 0 if binary.exists() else 1


def _nfo_refresh(settings: Settings) -> int:
    """Rewrite NFO + artwork for obtained videos in the music-videos share.

    A maintenance command like ``migrate`` and ``upgrade-ytdlp``: no job row (the ``job.type``
    CHECK is not widened for it), no network, and it ignores ``VIBARR_WRITE_NFO`` — an explicit
    operator request prints one JSON summary line.
    """
    try:
        settings.config_dir.mkdir(parents=True, exist_ok=True)
        db.migrate(settings.db_path)
        conn = db.connect(settings.db_path)
        try:
            report = nfo.backfill(settings, conn)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - surface a maintenance failure as exit 1
        logger.exception("nfo-refresh failed", extra={"event": "nfo_refresh_failed"})
        print(json.dumps({"error": type(exc).__name__}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(report.as_dict(), ensure_ascii=False))
    return 0


def _rename_share(settings: Settings) -> int:
    """Rename obtained music-videos-share files to the tokenless share name.

    A maintenance command like ``nfo-refresh``: no job row, no network, never touches
    media content, and it prints one JSON summary line.  Exit 0 after a completed pass
    (conflicts, missing and outside paths are reported in the summary); 1 only when the
    pass itself raised.
    """
    try:
        settings.config_dir.mkdir(parents=True, exist_ok=True)
        db.migrate(settings.db_path)
        conn = db.connect(settings.db_path)
        try:
            report = rename.rename_share(settings, conn)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - surface a maintenance failure as exit 1
        logger.exception("rename-share failed", extra={"event": "rename_share_failed"})
        print(json.dumps({"error": type(exc).__name__}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(report.as_dict(), ensure_ascii=False))
    return 0


def _upgrade_share(settings: Settings) -> int:
    """Move an existing music-videos share into the plex-series layout in place.

    A maintenance command like ``rename-share``: no job row, no network, never rewrites
    media content, and it prints one JSON summary line.  Exit 0 after a completed pass
    (conflicts, missing and outside paths are reported in the summary); 1 only when the
    pass itself raised.
    """
    try:
        settings.config_dir.mkdir(parents=True, exist_ok=True)
        db.migrate(settings.db_path)
        conn = db.connect(settings.db_path)
        try:
            report = upgrade.upgrade_share(settings, conn)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - surface a maintenance failure as exit 1
        logger.exception("upgrade-share failed", extra={"event": "upgrade_share_failed"})
        print(json.dumps({"error": type(exc).__name__}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(report.as_dict(), ensure_ascii=False))
    return 0


def _classify_content(settings: Settings, *, probe: bool = False, limit: int | None = None) -> int:
    """Classify stored videos by content type and re-apply the hold policy.

    A maintenance command like ``nfo-refresh``: no job row and one JSON summary line.
    Without ``--probe`` it never touches the network; ``--probe`` is an explicit operator
    request and therefore ignores ``VIBARR_PROBE_TITLES``.
    """
    try:
        settings.config_dir.mkdir(parents=True, exist_ok=True)
        db.migrate(settings.db_path)
        conn = db.connect(settings.db_path)
        try:
            prober = oembed.build_prober(settings) if probe else None
            report = reclassify.backfill(
                conn,
                probe=probe,
                limit=max(0, limit if limit is not None else settings.probe_limit),
                prober=prober,
            )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - surface a maintenance failure as exit 1
        logger.exception("classify-content failed", extra={"event": "classify_content_failed"})
        print(json.dumps({"error": type(exc).__name__}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(report.as_dict(), ensure_ascii=False))
    return 0


def _run(argv: Sequence[str], *, timeout: float) -> None:
    """Run one installer command; raise with a short reason when it fails."""
    completed = subprocess.run(  # noqa: S603 - argv built locally
        list(argv), capture_output=True, text=True, timeout=timeout, check=False
    )
    if completed.returncode != 0:
        tail = (completed.stderr or completed.stdout or "").strip().splitlines()[-3:]
        raise RuntimeError(f"{argv[0]} failed: {' | '.join(tail)}"[:500])


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vibarr", description="Vibarr music-video archiver")
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("serve", help="run the HTTP service")
    subcommands.add_parser("migrate", help="apply pending database migrations and exit")
    subcommands.add_parser("sync-artists", help="import artists from Lidarr/Plex")
    subcommands.add_parser("resolve-channels", help="resolve artist channels")
    discover = subcommands.add_parser(
        "discover", help="discover, score and queue music-video candidates"
    )
    discover.add_argument(
        "--artist-id",
        dest="artist_id",
        type=int,
        action="append",
        default=None,
        help="restrict the sweep to this artist id (repeatable)",
    )
    discover.add_argument("--limit", type=int, default=None, help="sweep at most N artists")
    sweep = subcommands.add_parser("sweep", help="download approved videos")
    sweep.add_argument(
        "--artist-id",
        dest="artist_id",
        type=int,
        action="append",
        default=None,
        help="restrict the sweep to this artist id (repeatable)",
    )
    sweep.add_argument("--limit", type=int, default=None, help="download at most N videos")
    subcommands.add_parser("resume", help="resume a paused download queue")
    upgrade = subcommands.add_parser(
        "upgrade-ytdlp", help="install a newer yt-dlp under /config (M3)"
    )
    upgrade.add_argument("--version", dest="ytdlp_version", default=None, help="yt-dlp version")
    subcommands.add_parser(
        "nfo-refresh", help="rewrite NFO + artwork for obtained videos in the music-videos share"
    )
    subcommands.add_parser(
        "rename-share",
        help="rename obtained music-videos-share files to the tokenless share name",
    )
    subcommands.add_parser(
        "upgrade-share",
        help="move an existing music-videos share into the Plex series layout (plex-series)",
    )
    classify = subcommands.add_parser(
        "classify-content",
        help="classify stored videos by content type and re-apply the hold policy",
    )
    classify.add_argument(
        "--probe",
        action="store_true",
        default=False,
        help=(
            "fetch YouTube oEmbed titles for unprobed auto and review rows "
            "(cached; at most --limit)"
        ),
    )
    classify.add_argument(
        "--limit",
        type=int,
        default=None,
        help="maximum oEmbed probes this run (default VIBARR_PROBE_LIMIT)",
    )
    subcommands.add_parser("version", help="print the version and exit")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch a subcommand; returns the process exit code."""
    args = _build_parser().parse_args(argv)
    command = str(args.command)

    if command == "version":
        print(__version__)
        return 0

    settings = load_settings()
    configure_logging(settings)
    bind_role("cli")
    if command not in {"serve", "migrate"}:  # ``serve`` applies saved values in the lifespan
        settings = runtime_settings.effective_settings(settings)

    if command == "serve":
        return _serve(settings)

    if command == "migrate":
        settings.config_dir.mkdir(parents=True, exist_ok=True)
        applied = db.migrate(settings.db_path)
        print(f"migrations applied: {applied if applied else 'none'}")
        return 0

    if command == "sync-artists":
        return _sync_artists(settings)

    if command == "resolve-channels":
        return _resolve_channels(settings)

    if command == "discover":
        return _discover(settings, tuple(args.artist_id or ()), args.limit)

    if command == "sweep":
        return _sweep(settings, tuple(args.artist_id or ()), args.limit)

    if command == "resume":
        return _resume(settings)

    if command == "upgrade-ytdlp":
        return _upgrade_ytdlp(settings, args.ytdlp_version)

    if command == "nfo-refresh":
        return _nfo_refresh(settings)

    if command == "rename-share":
        return _rename_share(settings)

    if command == "upgrade-share":
        return _upgrade_share(settings)

    if command == "classify-content":
        return _classify_content(settings, probe=bool(args.probe), limit=args.limit)

    milestone = _IMPLEMENTED_IN.get(command, "a later milestone")
    print(f"{command}: implemented in {milestone}", file=sys.stderr)
    return 2


if __name__ == "__main__":  # pragma: no cover - process entry point
    raise SystemExit(main())
