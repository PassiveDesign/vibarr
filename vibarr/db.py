"""SQLite connection helper and the forward-only, idempotent migration runner.

Several threads and processes write to the database: the API handlers (one connection per
request), the worker, the download pool, the scheduler and CLI commands.  WAL lets readers run
beside a writer, and SQLite's own lock admits one writer at a time.  Every connection applies the
same PRAGMAs.

Migrations are numbered SQL files applied in lexical order, one transaction per file, recorded
in ``schema_migrations``; re-running the runner is a no-op.  There are no down-migrations.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger("vibarr.db")

_MIGRATIONS_DIR = Path(__file__).with_name("migrations")
_SCHEMA_MIGRATIONS = (
    "CREATE TABLE IF NOT EXISTS schema_migrations ("
    "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
)


def connect(db_path: Path) -> sqlite3.Connection:
    """Open ``db_path`` with the project PRAGMAs (WAL, foreign keys, busy timeout)."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


@contextlib.contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Run the block as one write transaction: commit on success, roll back on any exception.

    Connections are in autocommit mode, so without this every statement commits on its own.
    Transactions do not nest: the block must not call ``conn.commit()`` or a helper that opens
    its own transaction.  Keep file and network work outside, because the write lock is held.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        conn.rollback()
        raise


def healthy(conn: sqlite3.Connection) -> bool:
    """True when the connection answers a trivial query."""
    try:
        row = conn.execute("SELECT 1").fetchone()
    except sqlite3.Error:
        return False
    return row is not None and int(row[0]) == 1


def read_setting(conn: sqlite3.Connection, key: str) -> object:
    """Decode one ``setting`` value, or ``None`` when the key is absent or unreadable."""
    row = conn.execute("SELECT value_json FROM setting WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    try:
        return json.loads(str(row["value_json"]))
    except ValueError:
        return None


def write_setting(conn: sqlite3.Connection, key: str, value: object) -> None:
    """Upsert one ``setting`` row (runtime UI state: pause flag, debounce timestamps, …)."""
    conn.execute(
        "INSERT INTO setting (key, value_json, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, "
        "updated_at = excluded.updated_at",
        (
            key,
            json.dumps(value, ensure_ascii=False),
            datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        ),
    )


def migration_files(migrations_dir: Path | None = None) -> list[tuple[int, Path]]:
    """Every migration file as ``(version, path)``, ordered by version."""
    directory = _MIGRATIONS_DIR if migrations_dir is None else migrations_dir
    found: list[tuple[int, Path]] = []
    for path in sorted(directory.glob("*.sql")):
        prefix = path.name.split("_", 1)[0]
        try:
            version = int(prefix)
        except ValueError as exc:
            raise RuntimeError(
                f"migration file {path.name!r} does not start with a version"
            ) from exc
        found.append((version, path))
    return found


def applied_versions(conn: sqlite3.Connection) -> set[int]:
    """Versions already recorded in ``schema_migrations``."""
    rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
    return {int(row[0]) for row in rows}


def migrate(db_path: Path, migrations_dir: Path | None = None) -> list[int]:
    """Apply every unapplied migration; return the versions applied by this call."""
    conn = connect(db_path)
    try:
        conn.execute(_SCHEMA_MIGRATIONS)
        already = applied_versions(conn)
        applied: list[int] = []
        for version, path in migration_files(migrations_dir):
            if version in already:
                continue
            sql = path.read_text(encoding="utf-8")
            applied_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            script = (
                "BEGIN;\n"
                f"{sql}\n"
                "INSERT INTO schema_migrations (version, applied_at) "
                f"VALUES ({version}, '{applied_at}');\n"
                "COMMIT;"
            )
            try:
                conn.executescript(script)
            except sqlite3.Error:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
            logger.info("applied migration %s", path.name, extra={"event": "migration_applied"})
            applied.append(version)
        return applied
    finally:
        conn.close()
