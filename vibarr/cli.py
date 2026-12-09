"""Command line entry point: ``python -m vibarr.cli <command>``.

``serve``, ``migrate``, ``version``, ``sync-artists`` and ``resolve-channels`` are live at
M1.  The remaining subcommands exist with their final names so later milestones only fill
their bodies; until then they exit 2 and say which milestone implements them.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import uvicorn

from vibarr import __version__, channels, db, discovery, sync, worker
from vibarr.adapters.base import HttpJsonTransport
from vibarr.adapters.musicbrainz import MusicBrainzAdapter
from vibarr.api.app import create_app
from vibarr.config import Settings, load_settings
from vibarr.log import bind_role, configure_logging, job_context
from vibarr.models import JobType

logger = logging.getLogger("vibarr.cli")

_IMPLEMENTED_IN = {
    "sweep": "M3",
    "upgrade-ytdlp": "M3",
}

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
    """
    if os.geteuid() != 0:
        return False
    if not path.exists():
        return False
    for root, dirs, files in os.walk(path):
        os.chown(root, puid, pgid)
        for name in dirs:
            os.chown(os.path.join(root, name), puid, pgid)
        for name in files:
            os.chown(os.path.join(root, name), puid, pgid)
    return True


def _serve(settings: Settings) -> int:
    settings.config_dir.mkdir(parents=True, exist_ok=True)
    chown_config_dir(settings.config_dir, settings.puid, settings.pgid)
    drop_privileges(settings.puid, settings.pgid)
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
        report = sync.sync_all(settings, conn, lidarr=lidarr, plex=plex)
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
    subcommands.add_parser("sweep", help="download approved videos (M3)")
    upgrade = subcommands.add_parser(
        "upgrade-ytdlp", help="install a newer yt-dlp under /config (M3)"
    )
    upgrade.add_argument("--version", dest="ytdlp_version", default=None, help="yt-dlp version")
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

    milestone = _IMPLEMENTED_IN.get(command, "a later milestone")
    print(f"{command}: implemented in {milestone}", file=sys.stderr)
    return 2


if __name__ == "__main__":  # pragma: no cover - process entry point
    raise SystemExit(main())
