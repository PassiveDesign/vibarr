"""Sidecar writers: the NFO profiles, artwork and the embedded tags (plan §0.7, §M3).

Two NFO profiles exist, chosen by ``VIBARR_NFO_PROFILE``:

* ``kodi`` (default) — the Kodi ``<musicvideo>`` document beside every placed file, written to
  ``<video stem>.nfo`` (title, artist, album, year, track, director, release date, summary,
  genres and the provenance block), plus ``<video stem>-thumb.jpg`` and — **only** in
  Vibarr-owned global artist folders — ``poster.jpg`` / ``fanart.jpg``.  They are never written
  inside an album directory: there they would override the album's own art (plan §0.7,
  ASSUMPTIONS #5);
* ``plex`` — for files stored under ``VIBARR_MUSICVIDEOS_DIR`` (global/symlink placements): a
  Kodi-valid ``<movie>`` document at the same ``<video stem>.nfo`` path, which Plex's
  first-party **Plex NFO Movie** agent reads, plus Plex's documented stem-keyed shared-folder
  artwork names (``<stem>.jpg`` poster and ``<stem>-fanart.jpg`` background).  The artist is a
  ``<set><name>`` collection and the YouTube id is the single ``<uniqueid type="vibarr">``.
  Nothing is ever deleted: files written by earlier releases are left in place.

The same metadata is embedded into the MP4 through ``mutagen`` (title/artist/album/year/track
/genre plus freeform provenance atoms) and served as JSON by the video API, so all views
agree.  Embedding is best-effort: a tag failure never fails a completed download, it is logged
with the job id and the ``.nfo`` remains the source of truth.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, cast
from xml.sax.saxutils import escape

from vibarr import storage
from vibarr.config import NfoProfile, Settings
from vibarr.models import ContentType

logger = logging.getLogger("vibarr.nfo")

#: Human-readable genre emitted for each content type (no genre source exists in the imported
#: Lidarr data, so the content type *is* the genre — never an invented artist genre).
CONTENT_GENRES: Final[dict[str, str]] = {
    "music_video": "Music Video",
    "live": "Live",
    "lyrics": "Lyric Video",
    "concert": "Concert",
    "interview": "Interview",
    "behind_the_scenes": "Behind the Scenes",
}

MAX_SUMMARY_CHARS: Final[int] = 1200

#: Plex's documented shared-folder, stem-keyed local-asset names (findings §2.2): the poster
#: is ``<video stem>.jpg`` and the background is ``<video stem>-fanart.jpg``.
PLEX_POSTER_SUFFIX: Final[str] = ".jpg"
PLEX_FANART_SUFFIX: Final[str] = "-fanart.jpg"

_URL_RE: Final[re.Pattern[str]] = re.compile(r"https?://\S+")
_ISO_DATE_RE: Final[re.Pattern[str]] = re.compile(r"^\d{4}-\d{2}-\d{2}")
_HASHTAG_RE: Final[re.Pattern[str]] = re.compile(r"(?:^|\s)#\w+")
_CREDIT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?im)^\s*(?:directed by|director|produced by|follow|subscribe|listen|stream|"
    r"buy|download|shop|tour|credits?)\b.*$"
)
_WHITESPACE_RE: Final[re.Pattern[str]] = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class Metadata:
    """Everything written to ``.nfo`` / tags / JSON for one video."""

    video_id: str
    title: str
    artist: str
    song_title: str
    content_type: ContentType
    album: str | None = None
    album_artist: str | None = None
    year: int | None = None
    track_number: int | None = None
    label: str | None = None
    director: str | None = None
    release_date: str | None = None
    summary: str | None = None
    genres: tuple[str, ...] = ()
    source_url: str | None = None
    channel: str | None = None
    downloaded_at: str | None = None
    quality: str | None = None
    extra: dict[str, str] = field(default_factory=dict)

    def genre_list(self) -> tuple[str, ...]:
        """Declared genres, falling back to the content-type genre."""
        if self.genres:
            return self.genres
        return (CONTENT_GENRES.get(self.content_type, "Music Video"),)


def clean_summary(description: str | None) -> str | None:
    """Strip URLs, hashtags and credit lines from an upload description, collapse whitespace."""
    if not description:
        return None
    text = _URL_RE.sub(" ", description.replace("\r\n", "\n"))
    text = _CREDIT_RE.sub(" ", text)
    text = _HASHTAG_RE.sub(" ", text)
    text = _WHITESPACE_RE.sub(" ", text).strip(" -–—\t")
    if not text:
        return None
    return text[:MAX_SUMMARY_CHARS].rstrip()


def _tag(name: str, value: object) -> str:
    if value is None or value == "":
        return ""
    return f"  <{name}>{escape(str(value))}</{name}>\n"


def movie_genres(meta: Metadata) -> tuple[str, ...]:
    """Genres for the ``<movie>`` profile: the declared genres plus ``Music Video``."""
    genres = list(meta.genre_list())
    if "Music Video" not in genres:
        genres.append("Music Video")
    return tuple(genres)


def movie_nfo_xml(meta: Metadata) -> str:
    """Render the ``<movie>`` NFO Plex's first-party NFO Movie agent reads (C16)."""
    lines = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>', "<movie>"]
    for name, value in (
        ("title", meta.song_title or meta.title),
        ("originaltitle", meta.title),
        ("plot", meta.summary),
        ("premiered", meta.release_date),
        ("year", meta.year),
        ("studio", meta.label),
        ("director", meta.director),
    ):
        line = _tag(name, value)
        if line:
            lines.append(line.rstrip("\n"))
        if name == "year":
            for genre in movie_genres(meta):
                lines.append(f"  <genre>{escape(genre)}</genre>")
    if meta.artist:
        lines.extend(("  <set>", f"    <name>{escape(meta.artist)}</name>", "  </set>"))
    lines.append(f'  <uniqueid type="vibarr" default="true">{escape(meta.video_id)}</uniqueid>')
    lines.append("</movie>")
    return "\n".join(lines) + "\n"


def nfo_xml(meta: Metadata, *, profile: NfoProfile = "kodi") -> str:
    """Render the sidecar document for ``profile``: ``kodi`` musicvideo or ``plex`` movie."""
    if profile == "plex":
        return movie_nfo_xml(meta)
    return _musicvideo_nfo_xml(meta)


def _musicvideo_nfo_xml(meta: Metadata) -> str:
    """Render the Kodi musicvideo ``.nfo`` document."""
    lines = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>', "<musicvideo>"]
    body = "".join(
        _tag(name, value)
        for name, value in (
            ("title", meta.song_title or meta.title),
            ("artist", meta.artist),
            ("album", meta.album),
            ("albumartist", meta.album_artist),
            ("year", meta.year),
            ("track", meta.track_number),
            ("studio", meta.label),
            ("director", meta.director),
            ("premiered", meta.release_date),
            ("plot", meta.summary),
            ("runtime", None),
        )
    )
    lines.append(body.rstrip("\n"))
    for genre in meta.genre_list():
        lines.append(f"  <genre>{escape(genre)}</genre>")
    lines.append(f'  <uniqueid type="youtube" default="true">{escape(meta.video_id)}</uniqueid>')
    provenance = (
        ("source", meta.source_url),
        ("video_id", meta.video_id),
        ("channel", meta.channel),
        ("downloaded_at", meta.downloaded_at),
        ("quality", meta.quality),
    )
    for name, value in provenance:
        line = _tag(name, value)
        if line:
            lines.append(line.rstrip("\n"))
    for key, value in meta.extra.items():
        line = _tag(key, value)
        if line:
            lines.append(line.rstrip("\n"))
    lines.append("</musicvideo>")
    return "\n".join(lines) + "\n"


def write_nfo(video_path: Path, meta: Metadata, *, profile: NfoProfile = "kodi") -> Path:
    """Write ``<video stem>.nfo`` beside the video, atomically, for ``profile``."""
    target = video_path.with_suffix(".nfo")
    storage.atomic_write(target, nfo_xml(meta, profile=profile))
    return target


def write_artwork(
    video_path: Path,
    thumbnail: Path | None,
    *,
    folder_art: bool,
    profile: NfoProfile = "kodi",
) -> tuple[Path, ...]:
    """Copy the thumbnail to the profile's artwork names beside the video.

    ``kodi``: ``<stem>-thumb.jpg`` and, in an owned folder, the folder art.
    ``plex``: the documented shared-folder per-file names ``<stem>.jpg`` (poster) and
    ``<stem>-fanart.jpg`` (background); no ``-thumb.jpg`` and no folder art (C17).
    """
    written: list[Path] = []
    if thumbnail is None or not thumbnail.is_file():
        return ()
    stem = video_path.with_suffix("")
    if profile == "plex":
        for suffix in (PLEX_POSTER_SUFFIX, PLEX_FANART_SUFFIX):
            target = stem.parent / f"{stem.name}{suffix}"
            try:
                storage.atomic_copy(thumbnail, target)
            except OSError:
                logger.warning(
                    "could not write plex artwork sidecar",
                    extra={"event": "artwork_failed", "path": str(target)},
                )
                continue
            written.append(target)
        return tuple(written)
    thumb = stem.parent / f"{stem.name}-thumb.jpg"
    try:
        thumb.write_bytes(thumbnail.read_bytes())
    except OSError:
        logger.warning(
            "could not write thumbnail sidecar",
            extra={"event": "artwork_failed", "path": str(thumb)},
        )
        return ()
    written.append(thumb)
    if folder_art:
        for name in ("poster.jpg", "fanart.jpg"):
            target = video_path.parent / name
            if target.exists():
                continue
            try:
                shutil.copyfile(thumbnail, target)
            except OSError:
                logger.warning(
                    "could not write folder art",
                    extra={"event": "artwork_failed", "path": str(target)},
                )
                continue
            written.append(target)
    return tuple(written)


def embed_metadata(video_path: Path, meta: Metadata) -> bool:
    """Write title/artist/album/year/track/genre + provenance into the MP4 tags."""
    try:
        from mutagen.mp4 import MP4, MP4FreeForm
    except ImportError:  # pragma: no cover - mutagen is a hard dependency
        return False
    try:
        tags = MP4(str(video_path))  # type: ignore[no-untyped-call]
        if tags.tags is None:
            tags.add_tags()  # type: ignore[no-untyped-call]
        assert tags.tags is not None  # narrowed by add_tags()
        tags.tags["\xa9nam"] = [meta.song_title or meta.title]
        tags.tags["\xa9ART"] = [meta.artist]
        if meta.album:
            tags.tags["\xa9alb"] = [meta.album]
        if meta.album_artist:
            tags.tags["aART"] = [meta.album_artist]
        if meta.year is not None:
            tags.tags["\xa9day"] = [str(meta.year)]
        if meta.track_number is not None:
            tags.tags["trkn"] = [(meta.track_number, 0)]
        tags.tags["\xa9gen"] = list(meta.genre_list())
        provenance = {
            "VIDEO_ID": meta.video_id,
            "SOURCE_URL": meta.source_url,
            "CHANNEL": meta.channel,
            "DOWNLOADED_AT": meta.downloaded_at,
            "QUALITY": meta.quality,
            "DIRECTOR": meta.director,
        }
        for key, value in provenance.items():
            if value:
                tags.tags[f"----:com.apple.iTunes:{key}"] = [MP4FreeForm(value.encode("utf-8"))]
        tags.save()
    except Exception as exc:  # noqa: BLE001 - tagging must never fail a download
        logger.warning(
            "embedded tag write failed",
            extra={"event": "tag_embed_failed", "error_type": type(exc).__name__},
        )
        return False
    return True


# --------------------------------------------------------------------------- backfill (C19)


@dataclass(frozen=True, slots=True)
class BackfillReport:
    """Counts for one ``nfo-refresh`` pass; ``as_dict()`` is the one JSON summary line."""

    checked: int = 0
    written: int = 0
    unchanged: int = 0
    missing: int = 0
    skipped_outside: int = 0

    def as_dict(self) -> dict[str, int]:
        """JSON-ready summary printed by the CLI."""
        return {
            "checked": self.checked,
            "written": self.written,
            "unchanged": self.unchanged,
            "missing": self.missing,
            "skipped_outside": self.skipped_outside,
        }


def _write_if_changed(target: Path, data: bytes) -> bool:
    """Atomically write ``data`` unless the file already holds exactly these bytes."""
    try:
        if target.is_file() and target.read_bytes() == data:
            return False
    except OSError:
        pass
    storage.atomic_write(target, data)
    return True


def _sibling_info_json(video_path: Path) -> dict[str, object]:
    """The ``<stem>.info.json`` yt-dlp left beside ``video_path``, or ``{}``."""
    path = video_path.with_name(f"{video_path.stem}.info.json")
    try:
        decoded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(decoded, dict):
        return {}
    return cast("dict[str, object]", decoded)


def _iso_date(raw: str | None) -> str | None:
    """``YYYY-MM-DD`` from an ISO-8601 timestamp prefix, else ``None``."""
    if not raw or not _ISO_DATE_RE.match(raw):
        return None
    return raw[:10]


def _artwork_source(video_path: Path) -> Path | None:
    """The first existing artwork file for the video: the kodi thumb, poster, then fanart."""
    stem = video_path.with_suffix("")
    for suffix in ("-thumb.jpg", PLEX_POSTER_SUFFIX, PLEX_FANART_SUFFIX):
        candidate = stem.parent / f"{stem.name}{suffix}"
        if candidate.is_file():
            return candidate
    return None


def backfill(settings: Settings, conn: sqlite3.Connection) -> BackfillReport:
    """Rewrite NFO + artwork for every obtained video under ``VIBARR_MUSICVIDEOS_DIR``.

    Idempotent: files whose bytes already match are left untouched, so a second run reports
    ``written: 0``.  Never reads or writes the media file, never deletes anything, never
    calls the network, and ignores ``VIBARR_WRITE_NFO`` (an explicit operator request).
    Paths outside the share are refused before any read or write.
    """
    from vibarr import download  # function-local import: download imports nfo at module level

    checked = written_count = unchanged = missing = skipped_outside = 0
    for video in download.obtained_videos(conn):
        if not video.path:
            continue
        path = Path(video.path)
        if not storage.is_within(settings.musicvideos_dir, path):
            skipped_outside += 1
            continue
        checked += 1
        if not path.is_file():
            missing += 1
            continue
        info = _sibling_info_json(path)
        release_date = download.release_date(info) or _iso_date(video.published_at)
        meta = download.assemble_metadata(
            video,
            release_date=release_date,
            director=None,
            downloaded_at=video.downloaded_at,
            quality=video.quality,
        )
        profile = settings.nfo_profile  # this command only ever visits the music-videos share
        changed = _write_if_changed(
            path.with_suffix(".nfo"), nfo_xml(meta, profile=profile).encode("utf-8")
        )
        if profile == "plex":
            source = _artwork_source(path)
            if source is not None:
                data = source.read_bytes()
                stem = path.with_suffix("")
                poster = _write_if_changed(stem.parent / f"{stem.name}.jpg", data)
                fanart = _write_if_changed(stem.parent / f"{stem.name}-fanart.jpg", data)
                changed = poster or fanart or changed
        written_count += 1 if changed else 0
        unchanged += 0 if changed else 1
    return BackfillReport(
        checked=checked,
        written=written_count,
        unchanged=unchanged,
        missing=missing,
        skipped_outside=skipped_outside,
    )
