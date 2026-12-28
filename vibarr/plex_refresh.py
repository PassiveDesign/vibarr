"""Plex exposure v1: partial section scan plus per-artist metadata refresh, debounced.

Filesystem placement alone is not enough: Plex only learns about a new local video after a
library scan, and an artist only attaches it after its *own* metadata refresh (findings §4d:
"After adding the local video files … you'll need to do a Refresh of the corresponding
artist").  So one completed batch does two calls per touched artist, in this order:

1. ``GET /library/sections/{id}/refresh?path=<artist directory>`` — the vendor-documented
   partial scan (findings §4a; Plex ≥ 1.20.0.3125).
2. ``PUT /library/metadata/{ratingKey}/refresh`` — the item refresh (findings §4c listed it as
   unverified; the M4 probe answered ``GET → 404`` and ``PUT → 200``, so ``PUT`` is what is sent).

Debounce (plan §0.4): at most one scan+refresh per artist per
``VIBARR_PLEX_REFRESH_ARTIST_DEBOUNCE_S`` (default 600 s), and at most one *library-wide*
operation per ``VIBARR_PLEX_REFRESH_LIBRARY_DEBOUNCE_S`` (default 3600 s) — the library-wide
operation being the artist listing (``/library/sections/{id}/all?type=8``) used to map an
artist to its ``ratingKey``, and the full-section scan used when an artist has no directory
we can name.  Both are cached in the ``setting`` table, so a restart does not lose them.

Failures never crash a batch: each one is logged, written as an ``event kind='plex_refresh'``
row and surfaced on ``/ui/settings`` (the banner reads the same rows back).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from vibarr import db, naming, storage
from vibarr.adapters.base import AdapterError, HttpJsonTransport
from vibarr.adapters.plex import PlexAdapter, section_key_or_raise
from vibarr.config import Settings

logger = logging.getLogger("vibarr.plex_refresh")

#: Per-artist debounce bookkeeping key prefix: ``plex.artist_refresh_at.<artist_id>``.
ARTIST_DEBOUNCE_KEY: Final[str] = "plex.artist_refresh_at"
#: Library-wide (artist listing / full scan) debounce timestamp.
LIBRARY_REFRESH_KEY: Final[str] = "plex.library_refresh_at"
#: Debounce timestamp for the optional Music Videos (movie-type) section scan.
VIDEO_SECTION_REFRESH_KEY: Final[str] = "plex.video_section_refresh_at"
#: Cached ``{mbid|name → ratingKey}`` map from the last artist listing.
ARTIST_INDEX_KEY: Final[str] = "plex.artist_index"

EVENT_KIND: Final[str] = "plex_refresh"


@dataclass(frozen=True, slots=True)
class ArtistRefresh:
    """What happened for one artist in one batch."""

    artist_id: int
    artist_name: str
    rating_key: str | None = None
    scoped_path: str | None = None
    scanned: bool = False
    metadata_refreshed: bool = False
    debounced: bool = False
    error: str | None = None
    note: str | None = None

    def as_dict(self) -> dict[str, object]:
        """JSON-ready shape (also the ``event`` payload)."""
        return {
            "artist_id": self.artist_id,
            "artist": self.artist_name,
            "rating_key": self.rating_key,
            "path": self.scoped_path,
            "scanned": self.scanned,
            "metadata_refreshed": self.metadata_refreshed,
            "debounced": self.debounced,
            "error": self.error,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class SectionRefresh:
    """The optional Music Videos section scan that follows a batch."""

    section_id: int
    scanned: bool = False
    error: str | None = None

    def as_dict(self) -> dict[str, object]:
        """JSON-ready shape for the report and the event payload."""
        return {"section_id": self.section_id, "scanned": self.scanned, "error": self.error}


@dataclass(frozen=True, slots=True)
class RefreshReport:
    """Outcome of one refresh pass; ``failed`` lists the artists that hit an error."""

    enabled: bool = False
    section_id: int | None = None
    library_scan: bool = False
    skipped: int = 0
    artists: tuple[ArtistRefresh, ...] = field(default_factory=tuple)
    error: str | None = None
    video_section: SectionRefresh | None = None

    @property
    def refreshed(self) -> tuple[ArtistRefresh, ...]:
        """Artists whose scan or metadata refresh actually ran."""
        return tuple(a for a in self.artists if a.scanned or a.metadata_refreshed)

    @property
    def failed(self) -> tuple[ArtistRefresh, ...]:
        """Artists whose Plex calls raised (these are the UI banner's rows)."""
        return tuple(a for a in self.artists if a.error is not None)

    def as_dict(self) -> dict[str, object]:
        """JSON-ready summary for the API, the job log and the CLI."""
        return {
            "enabled": self.enabled,
            "section_id": self.section_id,
            "library_scan": self.library_scan,
            "skipped": self.skipped,
            "refreshed": len(self.refreshed),
            "failed": len(self.failed),
            "error": self.error,
            "artists": [artist.as_dict() for artist in self.artists],
            "video_section": (
                self.video_section.as_dict() if self.video_section is not None else None
            ),
        }


def enabled(settings: Settings) -> bool:
    """True when the refresh may run: mode ``auto`` and both Plex settings present."""
    return settings.plex_refresh == "auto" and bool(settings.plex_url) and bool(settings.plex_token)


def video_section_enabled(settings: Settings) -> bool:
    """True when the optional Music Videos section scan is configured and Plex refresh runs."""
    return settings.plex_video_section_id > 0 and enabled(settings)


def build_adapter(settings: Settings) -> PlexAdapter:
    """The live adapter used by the batch hook and the worker job."""
    return PlexAdapter(settings.plex_url, settings.plex_token, HttpJsonTransport(timeout_s=30.0))


def now_utc() -> datetime:
    """Current time as an aware UTC datetime."""
    return datetime.now(UTC)


# --------------------------------------------------------------------------- debounce state


def _read_setting(conn: sqlite3.Connection, key: str) -> object:
    return db.read_setting(conn, key)


def _write_setting(conn: sqlite3.Connection, key: str, value: object) -> None:
    db.write_setting(conn, key, value)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_time(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def _debounced(conn: sqlite3.Connection, key: str, *, window_s: int, now: datetime) -> bool:
    """True while the stored timestamp for ``key`` is inside ``window_s``."""
    last = _parse_time(_read_setting(conn, key))
    return last is not None and now - last < timedelta(seconds=max(0, window_s))


def _mark(conn: sqlite3.Connection, key: str, now: datetime) -> None:
    _write_setting(conn, key, _iso(now))


# --------------------------------------------------------------------------- artist targets


@dataclass(frozen=True, slots=True)
class ArtistRef:
    """The minimum an artist row contributes to a refresh."""

    id: int
    name: str
    mbid: str | None


def _artist_ref(conn: sqlite3.Connection, artist_id: int) -> ArtistRef | None:
    row = conn.execute("SELECT id, name, mbid FROM artist WHERE id = ?", (artist_id,)).fetchone()
    if row is None:
        return None
    return ArtistRef(
        id=int(row["id"]),
        name=str(row["name"]),
        mbid=str(row["mbid"]) if row["mbid"] is not None else None,
    )


def placed_artist_ids(conn: sqlite3.Connection) -> tuple[int, ...]:
    """Every artist with at least one placed file — the default refresh batch."""
    rows = conn.execute(
        "SELECT DISTINCT artist_id FROM video WHERE status IN ('downloaded', 'unlinked') "
        "AND path IS NOT NULL ORDER BY artist_id"
    ).fetchall()
    return tuple(int(row[0]) for row in rows)


def _artist_directory(music_dir: Path, path: Path) -> Path | None:
    """``<music_dir>/<first component of path>`` — the artist directory Plex scans."""
    if not storage.is_within(music_dir, path):
        return None
    try:
        relative = path.resolve(strict=False).relative_to(music_dir.resolve(strict=False))
    except (OSError, ValueError):
        return None
    if not relative.parts:
        return None
    return music_dir / relative.parts[0]


def artist_scan_path(
    settings: Settings, conn: sqlite3.Connection, artist: ArtistRef
) -> Path | None:
    """The artist's directory inside the music share, when one can be named on disk.

    Prefers a placed video (inline mode puts it beside the track), then the imported track
    paths, then ``<music_dir>/<sanitised artist name>``.  ``None`` means "nothing we can
    point a partial scan at", which makes the caller fall back to a library-wide scan.
    """
    queries = (
        "SELECT path FROM video WHERE artist_id = ? AND path IS NOT NULL ORDER BY updated_at DESC",
        "SELECT path FROM track_ref WHERE artist_id = ? AND has_file = 1 ORDER BY id",
    )
    for sql in queries:
        for row in conn.execute(sql, (artist.id,)).fetchall():
            candidate = _artist_directory(settings.music_dir, Path(str(row[0])))
            if candidate is not None and candidate.is_dir():
                return candidate
    fallback = settings.music_dir / (naming.sanitise(artist.name) or "")
    if fallback.name and fallback.is_dir():
        return fallback
    return None


# --------------------------------------------------------------------------- artist index


def _index_key(artist: ArtistRef) -> str:
    return f"name:{artist.name.strip().casefold()}"


def _load_index(conn: sqlite3.Connection, settings: Settings, now: datetime) -> dict[str, str]:
    """The cached ``mbid|name → ratingKey`` map, or an empty dict once it expires."""
    cached = _read_setting(conn, ARTIST_INDEX_KEY)
    if not isinstance(cached, dict):
        return {}
    fetched_at = _parse_time(cached.get("fetched_at"))
    if fetched_at is None:
        return {}
    if now - fetched_at >= timedelta(seconds=max(0, settings.plex_refresh_library_debounce_s)):
        return {}
    entries = cached.get("artists")
    if not isinstance(entries, dict):
        return {}
    return {str(key): str(value) for key, value in entries.items()}


def _store_index(conn: sqlite3.Connection, artists: dict[str, str], now: datetime) -> None:
    _write_setting(conn, ARTIST_INDEX_KEY, {"fetched_at": _iso(now), "artists": artists})


def _refresh_index(
    conn: sqlite3.Connection, adapter: PlexAdapter, section_id: int, now: datetime
) -> dict[str, str]:
    """Fetch the artist listing once and cache both MBID and name lookups.

    This is the *library-wide* read: the cache is what keeps it to one listing per
    ``VIBARR_PLEX_REFRESH_LIBRARY_DEBOUNCE_S``.  It deliberately does not consume the
    full-scan budget (``LIBRARY_REFRESH_KEY``) — those are different operations.
    """
    artists: dict[str, str] = {}
    for artist in adapter.artists(section_id):
        artists[f"name:{artist.name.strip().casefold()}"] = artist.rating_key
        if artist.mbid:
            artists[f"mbid:{artist.mbid}"] = artist.rating_key
    _store_index(conn, artists, now)
    return artists


def _lookup(index: dict[str, str], artist: ArtistRef) -> str | None:
    if artist.mbid:
        found = index.get(f"mbid:{artist.mbid}")
        if found is not None:
            return found
    return index.get(_index_key(artist))


# --------------------------------------------------------------------------- events


def _job_id() -> int | None:
    from vibarr.log import current_job_id

    raw = current_job_id()
    return int(raw) if raw.isdigit() else None


def record_event(conn: sqlite3.Connection, artist: ArtistRefresh) -> None:
    """Write the audit row the UI banner and ``/metrics`` read back."""
    payload = json.dumps(artist.as_dict(), ensure_ascii=False)
    conn.execute(
        "INSERT INTO event (ts, kind, artist_id, video_id, job_id, payload_json) "
        "VALUES (?, ?, ?, NULL, ?, ?)",
        (_iso(now_utc()), EVENT_KIND, artist.artist_id, _job_id(), payload),
    )


def record_section_event(conn: sqlite3.Connection, result: SectionRefresh) -> None:
    """Write the audit row for the optional section scan (same keys the banner/metrics read)."""
    payload = json.dumps(
        {
            "artist_id": None,
            "artist": "video_section",
            "section_id": result.section_id,
            "path": None,
            "rating_key": None,
            "scanned": result.scanned,
            "metadata_refreshed": False,
            "debounced": False,
            "error": result.error,
            "note": "video_section",
            "video_section_id": result.section_id,
        },
        ensure_ascii=False,
    )
    conn.execute(
        "INSERT INTO event (ts, kind, artist_id, video_id, job_id, payload_json) "
        "VALUES (?, ?, NULL, NULL, ?, ?)",
        (_iso(now_utc()), EVENT_KIND, _job_id(), payload),
    )


def recent_failures(conn: sqlite3.Connection, *, limit: int = 20) -> tuple[dict[str, object], ...]:
    """The most recent failed refresh rows, newest first — the settings-page banner."""
    rows = conn.execute(
        "SELECT ts, artist_id, payload_json FROM event WHERE kind = ? ORDER BY id DESC LIMIT ?",
        (EVENT_KIND, max(1, limit * 5)),
    ).fetchall()
    failures: list[dict[str, object]] = []
    for row in rows:
        try:
            payload = json.loads(str(row["payload_json"]))
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("error") is None:
            continue
        failures.append(
            {
                "ts": str(row["ts"]),
                "artist_id": int(row["artist_id"]) if row["artist_id"] is not None else None,
                "artist": payload.get("artist"),
                "error": payload.get("error"),
                "path": payload.get("path"),
            }
        )
        if len(failures) >= limit:
            break
    return tuple(failures)


# --------------------------------------------------------------------------- the batch hook


def refresh_after_batch(
    settings: Settings,
    conn: sqlite3.Connection,
    artist_ids: Sequence[int] | None = None,
    *,
    adapter: PlexAdapter | None = None,
    clock: Callable[[], datetime] | None = None,
    deleted_artist_id: int | None = None,
) -> RefreshReport:
    """Scan and refresh every touched artist, honouring both debounces.

    ``deleted_artist_id`` had a file deleted: it joins the batch, and neither it nor the Music
    Videos section waits for its debounce, because no later pass would report the deletion.

    ``artist_ids`` defaults to every artist with a placed file.  This function never raises:
    a Plex failure lands on the artist's result row and in the ``event`` table, and an
    unexpected error is logged and reported so a completed batch is never lost to it.
    """
    try:
        return _refresh_after_batch(
            settings,
            conn,
            artist_ids,
            adapter=adapter,
            clock=clock,
            deleted_artist_id=deleted_artist_id,
        )
    except Exception as exc:  # noqa: BLE001 - a refresh must never break a batch
        logger.exception("plex refresh crashed", extra={"event": "plex_refresh_error"})
        return RefreshReport(enabled=True, error=type(exc).__name__)


def request_after_deletion(settings: Settings, conn: sqlite3.Connection, artist_id: int) -> None:
    """Queue the refresh a placement queues, for a deletion; a failure never undoes one."""
    from vibarr import worker

    if not enabled(settings):
        return
    payload = {"deleted_artist_id": artist_id}
    try:
        queued = conn.execute(
            "SELECT 1 FROM job WHERE type = 'plex_refresh' AND state = 'queued' "
            "AND payload_json = ? LIMIT 1",
            (json.dumps(payload),),
        ).fetchone()
        # A running pass may have scanned before the deletion, so only a queued one counts.
        if queued is None:
            worker.enqueue(conn, "plex_refresh", payload)
    except sqlite3.Error:
        logger.exception("could not queue a plex refresh", extra={"event": "plex_refresh_error"})


def _refresh_after_batch(
    settings: Settings,
    conn: sqlite3.Connection,
    artist_ids: Sequence[int] | None,
    *,
    adapter: PlexAdapter | None,
    clock: Callable[[], datetime] | None,
    deleted_artist_id: int | None,
) -> RefreshReport:
    now = (clock or now_utc)()
    if not enabled(settings):
        return RefreshReport(enabled=False)

    try:
        client = adapter or build_adapter(settings)
        section_id = section_key_or_raise(client, settings.plex_section_id)
    except AdapterError as exc:
        logger.warning(
            "plex refresh unavailable",
            extra={"event": "plex_refresh_error", "error_class": exc.error_class},
        )
        return RefreshReport(enabled=True, error=exc.error_class)

    index = _load_index(conn, settings, now)
    if not index:
        try:
            index = _refresh_index(conn, client, section_id, now)
        except AdapterError as exc:
            logger.warning(
                "plex artist listing failed",
                extra={"event": "plex_refresh_error", "error_class": exc.error_class},
            )
            return RefreshReport(enabled=True, section_id=section_id, error=exc.error_class)

    artists: list[ArtistRefresh] = []
    skipped = 0
    library_scan = False

    targets = list(artist_ids if artist_ids is not None else placed_artist_ids(conn))
    if deleted_artist_id is not None and deleted_artist_id not in targets:
        targets.append(deleted_artist_id)

    for artist_id in targets:
        artist = _artist_ref(conn, artist_id)
        if artist is None:
            continue
        debounce_key = f"{ARTIST_DEBOUNCE_KEY}.{artist_id}"
        if artist_id != deleted_artist_id and _debounced(
            conn,
            debounce_key,
            window_s=settings.plex_refresh_artist_debounce_s,
            now=now,
        ):
            skipped += 1
            continue

        scoped = artist_scan_path(settings, conn, artist)
        rating_key = _lookup(index, artist)
        error: str | None = None
        note: str | None = None
        scanned = False
        refreshed = False

        if scoped is not None:
            try:
                client.refresh_section(section_id, scoped)
                scanned = True
            except AdapterError as exc:
                error = exc.error_class
        elif not _debounced(
            conn,
            LIBRARY_REFRESH_KEY,
            window_s=settings.plex_refresh_library_debounce_s,
            now=now,
        ):
            try:
                client.refresh_section(section_id)
                library_scan = True
                _mark(conn, LIBRARY_REFRESH_KEY, now)
            except AdapterError as exc:
                error = exc.error_class
        else:
            note = "no_artist_directory"

        if error is None and rating_key is not None:
            try:
                client.refresh_metadata(rating_key)
                refreshed = True
            except AdapterError as exc:
                error = exc.error_class
        elif error is None and rating_key is None:
            note = note or "artist_not_in_plex"

        result = ArtistRefresh(
            artist_id=artist.id,
            artist_name=artist.name,
            rating_key=rating_key,
            scoped_path=str(scoped) if scoped is not None else None,
            scanned=scanned,
            metadata_refreshed=refreshed,
            error=error,
            note=note,
        )
        artists.append(result)
        if error is None:
            _mark(conn, debounce_key, now)
        record_event(conn, result)
        logger.info(
            "plex refresh",
            extra={"event": "plex_refresh", **result.as_dict()},
        )

    video_section: SectionRefresh | None = None
    if video_section_enabled(settings):
        video_section_id = settings.plex_video_section_id
        if deleted_artist_id is None and _debounced(
            conn,
            VIDEO_SECTION_REFRESH_KEY,
            window_s=settings.plex_refresh_library_debounce_s,
            now=now,
        ):
            video_section = None  # inside the debounce window: no call, no event
        else:
            try:
                client.refresh_section(video_section_id)
                video_section = SectionRefresh(section_id=video_section_id, scanned=True)
                _mark(conn, VIDEO_SECTION_REFRESH_KEY, now)
            except AdapterError as exc:
                video_section = SectionRefresh(section_id=video_section_id, error=exc.error_class)
            record_section_event(conn, video_section)
            logger.info(
                "plex video section refresh",
                extra={"event": "plex_video_section_refresh", **video_section.as_dict()},
            )

    conn.commit()
    report = RefreshReport(
        enabled=True,
        section_id=section_id,
        library_scan=library_scan,
        skipped=skipped,
        artists=tuple(artists),
        video_section=video_section,
    )
    logger.info(
        "plex refresh pass finished",
        extra={
            "event": "plex_refresh_finished",
            "section_id": section_id,
            "refreshed": len(report.refreshed),
            "failed": len(report.failed),
            "skipped": skipped,
            "library_scan": library_scan,
        },
    )
    return report
