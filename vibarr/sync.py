"""Artist and track import: Lidarr primary, Plex secondary.

Import rules (plan §M1):

* artists are upserted by MBID, then Lidarr id, then Plex rating key, then name — a name
  never matches a row that holds a different MBID or Lidarr id;
* ``monitored`` is honoured — an unmonitored artist is stored with ``enabled = 0``;
* with ``VIBARR_SKIP_ARTISTS_WITHOUT_TRACKS`` and inline output, an artist with no track
  files stays stored and visible but is not swept (``enabled = 0``);
* ``enabled`` is derived on every Lidarr sync, and Plex never changes it;
* **every track Lidarr lists is imported**, with or without a file.  A fileless one has
  ``has_file = 0`` and an empty ``filename`` and ``path``; it updates in place when a file
  appears, and keeps its row when the file goes;
* ``track_ref.filename`` and ``path`` are the exact strings from Lidarr's ``trackFile.path``
  (joined from ``/trackfile`` when the track resource omits the embedded object) — never
  re-derived from a naming template;
* a path that does not start with ``VIBARR_MUSIC_DIR`` is recorded as an ``event`` of kind
  ``path_parity`` and logged loudly — the artist's inline placements are then a known fault,
  never guessed around.

Plex is read-only: its artist list maps ``mbid://…`` Guids onto artists and falls back to a
norm-equal name match.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from vibarr import track_rule
from vibarr.adapters.base import AdapterError
from vibarr.adapters.lidarr import (
    LidarrAdapter,
    LidarrAlbum,
    LidarrArtist,
    LidarrLink,
    LidarrTrack,
)
from vibarr.adapters.oembed import TitleProber
from vibarr.adapters.plex import PlexAdapter, section_key_or_raise
from vibarr.config import Settings
from vibarr.matching import norm

logger = logging.getLogger("vibarr.sync")


@dataclass(frozen=True, slots=True)
class SyncReport:
    """Counters for one artist-import run."""

    artists_seen: int = 0
    artists_inserted: int = 0
    artists_updated: int = 0
    artists_disabled_no_tracks: int = 0
    tracks_inserted: int = 0
    tracks_updated: int = 0
    tracks_fileless: int = 0
    #: Always 0 since v0.9.0; kept so the CLI's JSON keys do not change.
    tracks_skipped_fileless: int = 0
    tracks_skipped_no_path: int = 0
    path_parity_failures: int = 0
    videos_rejected: int = 0
    videos_restored: int = 0
    videos_deleted: int = 0

    def merge(self, other: SyncReport) -> SyncReport:
        """Sum two reports field-wise (Lidarr + Plex sources)."""
        return SyncReport(
            artists_seen=self.artists_seen + other.artists_seen,
            artists_inserted=self.artists_inserted + other.artists_inserted,
            artists_updated=self.artists_updated + other.artists_updated,
            artists_disabled_no_tracks=(
                self.artists_disabled_no_tracks + other.artists_disabled_no_tracks
            ),
            tracks_inserted=self.tracks_inserted + other.tracks_inserted,
            tracks_updated=self.tracks_updated + other.tracks_updated,
            tracks_fileless=self.tracks_fileless + other.tracks_fileless,
            tracks_skipped_fileless=self.tracks_skipped_fileless + other.tracks_skipped_fileless,
            tracks_skipped_no_path=self.tracks_skipped_no_path + other.tracks_skipped_no_path,
            path_parity_failures=self.path_parity_failures + other.path_parity_failures,
            videos_rejected=self.videos_rejected + other.videos_rejected,
            videos_restored=self.videos_restored + other.videos_restored,
            videos_deleted=self.videos_deleted + other.videos_deleted,
        )

    def as_dict(self) -> dict[str, int]:
        """JSON-ready counters."""
        return {
            "artists_seen": self.artists_seen,
            "artists_inserted": self.artists_inserted,
            "artists_updated": self.artists_updated,
            "artists_disabled_no_tracks": self.artists_disabled_no_tracks,
            "tracks_inserted": self.tracks_inserted,
            "tracks_updated": self.tracks_updated,
            "tracks_fileless": self.tracks_fileless,
            "tracks_skipped_fileless": self.tracks_skipped_fileless,
            "tracks_skipped_no_path": self.tracks_skipped_no_path,
            "path_parity_failures": self.path_parity_failures,
            "videos_rejected": self.videos_rejected,
            "videos_restored": self.videos_restored,
            "videos_deleted": self.videos_deleted,
        }


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_lidarr(settings: Settings) -> LidarrAdapter | None:
    """A live Lidarr adapter when the source is configured, else ``None``."""
    if not settings.lidarr_url or not settings.lidarr_api_key:
        return None
    from vibarr.adapters.base import HttpJsonTransport

    return LidarrAdapter(
        settings.lidarr_url, settings.lidarr_api_key, HttpJsonTransport(timeout_s=30.0)
    )


def build_plex(settings: Settings) -> PlexAdapter | None:
    """A live Plex adapter when the source is configured, else ``None``."""
    if not settings.plex_url or not settings.plex_token:
        return None
    from vibarr.adapters.base import HttpJsonTransport

    return PlexAdapter(settings.plex_url, settings.plex_token, HttpJsonTransport(timeout_s=30.0))


def rule_prober(settings: Settings) -> TitleProber | None:
    """The title prober a restored video needs, as in discovery; ``None`` when not used."""
    from vibarr.adapters import oembed

    if not settings.require_track_match or not settings.probe_titles:
        return None
    return oembed.build_prober(settings)


def _catalogue_gap(artist: LidarrArtist | None, tracks: tuple[LidarrTrack, ...]) -> str | None:
    """Why this fetch must not lead to a rejection or deletion, or ``None`` when it is complete."""
    if artist is None:
        return "artist_not_in_lidarr"
    if not tracks:
        return "zero_tracks"
    if any(track.path is None and (track.track_file_id or 0) > 0 for track in tracks):
        return "track_files_incomplete"
    if artist.total_track_count is None:
        return "track_count_unknown"
    if len(tracks) < artist.total_track_count:
        return "track_list_short"
    return None


def _log_rule_skipped(artist_id: int, reason: str) -> None:
    logger.warning(
        "track rule rejects and deletes nothing for this artist",
        extra={"event": "track_rule_skipped", "artist_id": artist_id, "reason": reason},
    )


def sync_all(
    settings: Settings,
    conn: sqlite3.Connection,
    *,
    lidarr: LidarrAdapter | None = None,
    plex: PlexAdapter | None = None,
    prober: TitleProber | None = None,
) -> SyncReport:
    """Import from every configured source and merge the counters."""
    report = SyncReport()
    if settings.artist_source in {"lidarr", "both"}:
        adapter = lidarr if lidarr is not None else build_lidarr(settings)
        if adapter is None:
            raise AdapterError("lidarr_unconfigured", "VIBARR_LIDARR_URL / _API_KEY missing")
        report = report.merge(sync_from_lidarr(settings, conn, adapter, prober=prober))
    if settings.artist_source in {"plex", "both"}:
        plex_adapter = plex if plex is not None else build_plex(settings)
        if plex_adapter is None:
            raise AdapterError("plex_unconfigured", "VIBARR_PLEX_URL / _TOKEN missing")
        report = report.merge(sync_from_plex(settings, conn, plex_adapter))
    return report


def sync_from_lidarr(
    settings: Settings,
    conn: sqlite3.Connection,
    adapter: LidarrAdapter,
    *,
    prober: TitleProber | None = None,
) -> SyncReport:
    """Import every Lidarr artist and every track it lists, with or without a file."""
    artists = adapter.artists()
    #: Artists whose tracks were imported; ``trusted`` is the subset with a complete list.
    synced: set[int] = set()
    trusted: set[int] = set()
    counts = {
        "seen": 0,
        "inserted": 0,
        "updated": 0,
        "disabled_no_tracks": 0,
        "tracks_inserted": 0,
        "tracks_updated": 0,
        "fileless": 0,
        "skipped_no_path": 0,
        "parity": 0,
    }
    for artist in artists:
        counts["seen"] += 1
        has_files = artist.track_file_count > 0
        artist_id, inserted = upsert_artist(
            conn,
            name=artist.name,
            mbid=artist.mbid,
            sort_name=artist.sort_name,
            lidarr_artist_id=artist.id,
            plex_rating_key=None,
            monitored=artist.monitored,
            overview=artist.overview,
            has_track_files=has_files,
            skip_without_tracks=(
                settings.skip_artists_without_tracks and settings.output_mode == "inline"
            ),
        )
        counts["inserted" if inserted else "updated"] += 1
        if _is_disabled_for_no_tracks(conn, artist_id):
            counts["disabled_no_tracks"] += 1

        tracks = adapter.tracks(artist.id)
        albums = adapter.albums(artist.id)
        track_counts = import_tracks(settings, conn, artist_id, tracks, albums)
        synced.add(artist_id)
        gap = _catalogue_gap(artist, tracks)
        if gap is None:
            trusted.add(artist_id)
        elif settings.require_track_match:
            _log_rule_skipped(artist_id, gap)
        counts["tracks_inserted"] += track_counts["inserted"]
        counts["tracks_updated"] += track_counts["updated"]
        counts["fileless"] += track_counts["fileless"]
        counts["skipped_no_path"] += track_counts["skipped_no_path"]
        counts["parity"] += track_counts["parity"]

    # Only after every artist was fetched: an error above changes no video.
    rule = track_rule.apply_after_sync(
        settings, conn, frozenset(synced), frozenset(trusted), prober=prober
    )
    report = SyncReport(
        artists_seen=counts["seen"],
        artists_inserted=counts["inserted"],
        artists_updated=counts["updated"],
        artists_disabled_no_tracks=counts["disabled_no_tracks"],
        tracks_inserted=counts["tracks_inserted"],
        tracks_updated=counts["tracks_updated"],
        tracks_fileless=counts["fileless"],
        tracks_skipped_no_path=counts["skipped_no_path"],
        path_parity_failures=counts["parity"],
        videos_rejected=rule.rejected,
        videos_restored=rule.restored,
        videos_deleted=rule.deleted,
    )
    logger.info("lidarr import finished", extra={"event": "lidarr_import", **report.as_dict()})
    return report


def sync_from_plex(
    settings: Settings, conn: sqlite3.Connection, adapter: PlexAdapter
) -> SyncReport:
    """Import Plex artists, mapping Guids to MBIDs with a name-match fallback."""
    section = section_key_or_raise(adapter, settings.plex_section_id)
    artists = adapter.artists(section)
    name_index = _name_index(conn)
    seen = inserted = updated = 0
    for entry in artists:
        seen += 1
        mbid = entry.mbid
        if mbid is None:
            match = name_index.get(norm(entry.name))
            if match is not None and match[2] is not None:
                mbid = match[2]
        _, was_inserted = upsert_artist(
            conn,
            name=entry.name,
            mbid=mbid,
            sort_name=None,
            lidarr_artist_id=None,
            plex_rating_key=entry.rating_key,
            monitored=True,
            overview=None,
            has_track_files=None,
            skip_without_tracks=False,
        )
        if was_inserted:
            inserted += 1
        else:
            updated += 1
    report = SyncReport(artists_seen=seen, artists_inserted=inserted, artists_updated=updated)
    logger.info("plex import finished", extra={"event": "plex_import", **report.as_dict()})
    return report


def _name_index(conn: sqlite3.Connection) -> dict[str, tuple[int, str, str | None]]:
    rows = conn.execute("SELECT id, name, mbid FROM artist").fetchall()
    return {
        norm(str(row["name"])): (
            int(row["id"]),
            str(row["name"]),
            str(row["mbid"]) if row["mbid"] is not None else None,
        )
        for row in rows
    }


def upsert_artist(
    conn: sqlite3.Connection,
    *,
    name: str,
    mbid: str | None,
    sort_name: str | None,
    lidarr_artist_id: int | None,
    plex_rating_key: str | None,
    monitored: bool,
    overview: str | None,
    has_track_files: bool | None,
    skip_without_tracks: bool,
) -> tuple[int, bool]:
    """Insert or update one artist; returns ``(artist_id, inserted)``."""
    existing = _find_artist(
        conn,
        mbid=mbid,
        lidarr_artist_id=lidarr_artist_id,
        plex_rating_key=plex_rating_key,
        name=name,
    )
    now = _now()
    disable = (not monitored) or (skip_without_tracks and has_track_files is False)
    if existing is None:
        cursor = conn.execute(
            "INSERT INTO artist (mbid, name, sort_name, lidarr_artist_id, plex_rating_key, "
            "monitored, enabled, has_track_files, overview, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                mbid,
                name,
                sort_name,
                lidarr_artist_id,
                plex_rating_key,
                int(monitored),
                0 if disable else 1,
                int(bool(has_track_files)),
                overview,
                now,
                now,
            ),
        )
        return int(cursor.lastrowid or 0), True

    artist_id = int(existing)
    if disable:
        enabled = 0
    elif has_track_files is not None:
        # Lidarr reported both inputs of the rule, so the automatic state is known again.
        enabled = 1
    else:
        # Plex knows neither: keep what the last Lidarr pass decided.
        row = conn.execute("SELECT enabled FROM artist WHERE id = ?", (artist_id,)).fetchone()
        enabled = int(row["enabled"])
    conn.execute(
        "UPDATE artist SET name = ?, sort_name = COALESCE(?, sort_name), "
        "mbid = COALESCE(?, mbid), lidarr_artist_id = COALESCE(?, lidarr_artist_id), "
        "plex_rating_key = COALESCE(?, plex_rating_key), monitored = ?, enabled = ?, "
        "has_track_files = CASE WHEN ? IS NULL THEN has_track_files ELSE ? END, "
        "overview = COALESCE(?, overview), updated_at = ? WHERE id = ?",
        (
            name,
            sort_name,
            mbid,
            lidarr_artist_id,
            plex_rating_key,
            int(monitored),
            enabled,
            None if has_track_files is None else int(has_track_files),
            int(bool(has_track_files)),
            overview,
            now,
            artist_id,
        ),
    )
    return artist_id, False


def _find_artist(
    conn: sqlite3.Connection,
    *,
    mbid: str | None,
    lidarr_artist_id: int | None,
    plex_rating_key: str | None,
    name: str,
) -> int | None:
    """The row for an incoming artist: by id first, then by a name without conflicting ids.

    The id lookups run first, so on the name lookup a row that still holds an MBID (or Lidarr
    id) while the incoming artist brings one can only hold a different one: a namesake.
    """
    lookups: list[tuple[str, object]] = []
    if mbid:
        lookups.append(("mbid = ?", mbid))
    if lidarr_artist_id is not None:
        lookups.append(("lidarr_artist_id = ?", lidarr_artist_id))
    if plex_rating_key:
        lookups.append(("plex_rating_key = ?", plex_rating_key))
    by_name = "name = ?"
    if mbid:
        by_name += " AND mbid IS NULL"
    if lidarr_artist_id is not None:
        by_name += " AND lidarr_artist_id IS NULL"
    lookups.append((by_name, name))
    for clause, value in lookups:
        row = conn.execute(
            f"SELECT id FROM artist WHERE {clause} ORDER BY id LIMIT 1", (value,)
        ).fetchone()
        if row is not None:
            return int(row["id"])
    return None


def _is_disabled_for_no_tracks(conn: sqlite3.Connection, artist_id: int) -> bool:
    row = conn.execute(
        "SELECT enabled, has_track_files FROM artist WHERE id = ?", (artist_id,)
    ).fetchone()
    return row is not None and int(row["enabled"]) == 0 and int(row["has_track_files"]) == 0


def import_tracks(
    settings: Settings,
    conn: sqlite3.Connection,
    artist_id: int,
    tracks: tuple[LidarrTrack, ...],
    albums: dict[int, LidarrAlbum],
) -> dict[str, int]:
    """Upsert every listed track; return the counters.

    A fileless track is stored with ``has_file = 0`` and an empty ``filename`` and ``path``.  It
    updates in place when a file appears, and keeps its row when the file goes.  When Lidarr
    reports a file but not its path, what an earlier sync stored is kept.
    """
    counts = {
        "inserted": 0,
        "updated": 0,
        "fileless": 0,
        "skipped_no_path": 0,
        "parity": 0,
    }
    now = _now()
    for track in tracks:
        path = track.path if track.has_file else None
        # Lidarr reports a file but not its path: keep what an earlier sync stored.
        path_unknown = path is None and (track.track_file_id or 0) > 0
        if path_unknown:
            counts["skipped_no_path"] += 1
        elif path is None:
            counts["fileless"] += 1
        elif not _path_matches_music_dir(settings.music_dir, path):
            counts["parity"] += 1
            _record_path_parity(conn, settings, artist_id, track)
        filename = Path(path).name if path is not None else ""
        album = albums.get(track.album_id) if track.album_id is not None else None
        existing = conn.execute(
            "SELECT id FROM track_ref WHERE lidarr_track_id = ?", (track.id,)
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO track_ref (artist_id, lidarr_track_id, lidarr_album_id, mbid, "
                "title, title_variants, album_title, album_year, duration_ms, "
                "absolute_track_number, has_file, filename, path, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, '[]', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    artist_id,
                    track.id,
                    track.album_id,
                    track.mbid,
                    track.title,
                    album.title if album is not None else None,
                    album.year if album is not None else None,
                    track.duration_ms,
                    track.absolute_track_number,
                    int(path is not None),
                    filename,
                    path or "",
                    now,
                    now,
                ),
            )
            counts["inserted"] += 1
        else:
            conn.execute(
                "UPDATE track_ref SET artist_id = ?, lidarr_album_id = ?, mbid = ?, title = ?, "
                "album_title = ?, album_year = ?, duration_ms = ?, absolute_track_number = ?, "
                "has_file = CASE WHEN ? THEN has_file ELSE ? END, "
                "filename = CASE WHEN ? THEN filename ELSE ? END, "
                "path = CASE WHEN ? THEN path ELSE ? END, updated_at = ? WHERE id = ?",
                (
                    artist_id,
                    track.album_id,
                    track.mbid,
                    track.title,
                    album.title if album is not None else None,
                    album.year if album is not None else None,
                    track.duration_ms,
                    track.absolute_track_number,
                    path_unknown,
                    int(path is not None),
                    path_unknown,
                    filename,
                    path_unknown,
                    path or "",
                    now,
                    int(existing["id"]),
                ),
            )
            counts["updated"] += 1
    conn.execute("UPDATE artist SET last_synced_at = ? WHERE id = ?", (now, artist_id))
    return counts


def _path_matches_music_dir(music_dir: Path, path: str) -> bool:
    root = str(music_dir).rstrip("/")
    return path == root or path.startswith(root + "/")


def _record_path_parity(
    conn: sqlite3.Connection, settings: Settings, artist_id: int, track: LidarrTrack
) -> None:
    payload = json.dumps(
        {
            "artist_id": artist_id,
            "track_id": track.id,
            "track_path": track.path,
            "music_dir": str(settings.music_dir),
        },
        ensure_ascii=False,
    )
    conn.execute(
        "INSERT INTO event (ts, kind, artist_id, payload_json) VALUES (?, 'path_parity', ?, ?)",
        (_now(), artist_id, payload),
    )
    logger.error(
        "track path is outside VIBARR_MUSIC_DIR: inline placement fails for this artist",
        extra={
            "event": "path_parity",
            "artist_id": artist_id,
            "track_id": track.id,
            "music_dir": str(settings.music_dir),
        },
    )


def sync_artist_tracks(
    settings: Settings,
    conn: sqlite3.Connection,
    artist_id: int,
    adapter: LidarrAdapter,
    *,
    prober: TitleProber | None = None,
) -> dict[str, int]:
    """Refresh one artist's tracks from Lidarr (API ``POST /api/artists/{id}/sync``)."""
    row = conn.execute("SELECT lidarr_artist_id FROM artist WHERE id = ?", (artist_id,)).fetchone()
    if row is None:
        raise LookupError(f"artist {artist_id} not found")
    lidarr_artist_id = row["lidarr_artist_id"]
    if lidarr_artist_id is None:
        raise AdapterError("artist_not_in_lidarr", f"artist {artist_id}")
    remote: LidarrArtist | None = None
    if settings.require_track_match:
        remote = next((a for a in adapter.artists() if a.id == int(lidarr_artist_id)), None)
    tracks = adapter.tracks(int(lidarr_artist_id))
    albums = adapter.albums(int(lidarr_artist_id))
    counts = import_tracks(settings, conn, artist_id, tracks, albums)
    synced = frozenset({artist_id})
    trusted = synced
    if settings.require_track_match:
        gap = _catalogue_gap(remote, tracks)
        if gap is not None:
            trusted = frozenset()
            _log_rule_skipped(artist_id, gap)
    rule = track_rule.apply_after_sync(settings, conn, synced, trusted, prober=prober)
    counts.update(
        videos_rejected=rule.rejected,
        videos_restored=rule.restored,
        videos_deleted=rule.deleted,
    )
    logger.info(
        "artist tracks refreshed",
        extra={"event": "artist_tracks_synced", "artist_id": artist_id, **counts},
    )
    return counts


def lidarr_link_index(adapter: LidarrAdapter) -> dict[int, tuple[LidarrLink, ...]]:
    """``artist id`` → ``links`` tuple, for channel resolution."""
    return {artist.id: artist.links for artist in adapter.artists()}
