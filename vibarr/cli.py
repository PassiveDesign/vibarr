"""Command line entry point: ``python -m vibarr.cli <command>``.

M0 implements ``serve``, ``migrate`` and ``version``.  The remaining subcommands exist with
their final names so later milestones only fill their bodies; at M0 they exit 2 and say which
milestone implements them.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from vibarr import __version__, db
from vibarr.api.app import create_app
from vibarr.config import Settings, load_settings
from vibarr.log import bind_role, configure_logging

logger = logging.getLogger("vibarr.cli")

_IMPLEMENTED_IN = {
    "sync-artists": "M1",
    "resolve-channels": "M1",
    "sweep": "M3",
    "upgrade-ytdlp": "M3",
}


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
        create_app(settings),
        host="0.0.0.0",  # noqa: S104 - the container is the network boundary
        port=settings.port,
        log_config=None,
        access_log=False,
    )
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vibarr", description="Vibarr music-video archiver")
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("serve", help="run the HTTP service")
    subcommands.add_parser("migrate", help="apply pending database migrations and exit")
    subcommands.add_parser("sync-artists", help="import artists from Lidarr/Plex (M1)")
    subcommands.add_parser("resolve-channels", help="resolve artist channels (M1)")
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

    milestone = _IMPLEMENTED_IN.get(command, "a later milestone")
    print(f"{command}: implemented in {milestone}", file=sys.stderr)
    return 2


if __name__ == "__main__":  # pragma: no cover - process entry point
    raise SystemExit(main())
