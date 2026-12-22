"""Sidecar writers: the NFO profiles, artwork and the embedded tags (plan §0.7, §M3).

Three NFO profiles exist, chosen by ``VIBARR_NFO_PROFILE``:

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
  Nothing is ever deleted: files written by earlier releases are left in place;
* ``plex-series`` — the Plex NFO Series TV layout for the same share: ``tvshow.nfo`` at the
  show root, ``<episodedetails>`` at ``<episode stem>.nfo``, ``<episode stem>.jpg`` episode
  art, show ``poster.jpg``/``fanart.jpg`` and the season ``Season01.jpg``; written by
  :func:`write_series_sidecars`.  Nothing is ever deleted.

The same metadata is embedded into the MP4 through ``mutagen`` (title/artist/album/year/track
/genre plus freeform provenance atoms) and served as JSON by the video API, so all views
agree.  Embedding is best-effort: a tag failure never fails a completed download, it is logged
with the job id and the ``.nfo`` remains the source of truth.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, cast
from xml.sax.saxutils import escape

from vibarr import naming, storage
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

#: Plex TV-library local-artwork names (findings §V6-1.2/§V6-4): ``tvshow.nfo`` at the show
#: root, ``poster.jpg`` (show poster), ``fanart.jpg`` (show background), ``Season01.jpg`` inside
#: the season folder.  The episode art is ``<episode stem>.jpg`` beside the episode.  The TV
#: docs have no ``-thumb.jpg`` and no ``-fanart.jpg`` at episode level.
SERIES_SHOW_NFO: Final[str] = "tvshow.nfo"
SERIES_SHOW_POSTER: Final[str] = "poster.jpg"
SERIES_SHOW_FANART: Final[str] = "fanart.jpg"
SERIES_SEASON_POSTER: Final[str] = "Season01.jpg"

_URL_RE: Final[re.Pattern[str]] = re.compile(r"https?://\S+")
_ISO_DATE_RE: Final[re.Pattern[str]] = re.compile(r"^\d{4}-\d{2}-\d{2}")
_HASHTAG_RE: Final[re.Pattern[str]] = re.compile(r"(?:^|\s)#\w+")
_CREDIT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?im)^\s*(?:directed by|director|produced by|follow|subscribe|listen|stream|"
    r"buy|download|shop|tour|credits?)\b.*$"
)
_WHITESPACE_RE: Final[re.Pattern[str]] = re.compile(r"\s+")
#: Everything outside the XML 1.0 ``Char`` production; no escaping makes these legal.
_XML_FORBIDDEN_RE: Final[re.Pattern[str]] = re.compile(
    r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]"
)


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
    artist_mbid: str | None = None
    episode_number: int | None = None
    extra: dict[str, str] = field(default_factory=dict)

    def genre_list(self) -> tuple[str, ...]:
        """Declared genres, falling back to the content-type genre."""
        if self.genres:
            return self.genres
        return (CONTENT_GENRES.get(self.content_type, "Music Video"),)


@dataclass(frozen=True, slots=True)
class ShowMeta:
    """Everything written to ``tvshow.nfo`` for one artist (the series layout's show)."""

    artist_id: int
    artist_name: str
    artist_mbid: str | None = None
    overview: str | None = None
    premiered: str | None = None
    genres: tuple[str, ...] = ()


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


def _xml_text(value: object) -> str:
    """``value`` as escaped element text, without the characters XML 1.0 forbids."""
    return escape(_XML_FORBIDDEN_RE.sub("", str(value)))


def _tag(name: str, value: object) -> str:
    text = "" if value is None else _xml_text(value)
    return f"  <{name}>{text}</{name}>\n" if text else ""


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
                lines.append(f"  <genre>{_xml_text(genre)}</genre>")
    if meta.artist:
        lines.extend(("  <set>", f"    <name>{_xml_text(meta.artist)}</name>", "  </set>"))
    lines.append(f'  <uniqueid type="vibarr" default="true">{_xml_text(meta.video_id)}</uniqueid>')
    lines.append("</movie>")
    return "\n".join(lines) + "\n"


def episode_nfo_xml(meta: Metadata) -> str:
    """Render the ``<episodedetails>`` NFO Plex's first-party NFO Series agent reads (C12)."""
    lines = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>', "<episodedetails>"]
    for name, value in (
        ("title", meta.song_title or meta.title),
        ("showtitle", meta.artist),
        ("season", naming.SEASON_NUMBER),
        ("episode", meta.episode_number),
        ("plot", meta.summary),
        ("aired", meta.release_date),
        ("premiered", meta.release_date),
        ("director", meta.director),
    ):
        line = _tag(name, value)
        if line:
            lines.append(line.rstrip("\n"))
    lines.append(f'  <uniqueid type="vibarr" default="true">{_xml_text(meta.video_id)}</uniqueid>')
    lines.append("</episodedetails>")
    return "\n".join(lines) + "\n"


def show_nfo_xml(show: ShowMeta) -> str:
    """Render the ``<tvshow>`` NFO Plex's first-party NFO Series agent reads (C12)."""
    lines = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>', "<tvshow>"]
    for name, value in (
        ("title", show.artist_name),
        ("plot", clean_summary(show.overview)),
        ("premiered", show.premiered),
    ):
        line = _tag(name, value)
        if line:
            lines.append(line.rstrip("\n"))
    for genre in show.genres:
        lines.append(f"  <genre>{_xml_text(genre)}</genre>")
    if show.artist_mbid:
        lines.append(
            '  <uniqueid type="musicbrainz" default="true">'
            f"{_xml_text(show.artist_mbid)}</uniqueid>"
        )
    else:
        lines.append(
            f'  <uniqueid type="vibarr" default="true">vibarr-artist-{show.artist_id}</uniqueid>'
        )
    lines.append("</tvshow>")
    return "\n".join(lines) + "\n"


def nfo_xml(meta: Metadata, *, profile: NfoProfile = "kodi") -> str:
    """Render the sidecar for ``profile``: kodi musicvideo, plex movie or series episode."""
    if profile == "plex":
        return movie_nfo_xml(meta)
    if profile == "plex-series":
        return episode_nfo_xml(meta)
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
        lines.append(f"  <genre>{_xml_text(genre)}</genre>")
    lines.append(f'  <uniqueid type="youtube" default="true">{_xml_text(meta.video_id)}</uniqueid>')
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
    ``plex-series``: only ``<episode stem>.jpg`` beside the episode (findings §V6-4);
    the show and season images are written by :func:`write_series_sidecars`.
    """
    written: list[Path] = []
    if thumbnail is None or not thumbnail.is_file():
        return ()
    stem = video_path.with_suffix("")
    if profile == "plex-series":
        target = stem.parent / f"{stem.name}{PLEX_POSTER_SUFFIX}"
        try:
            storage.atomic_copy(thumbnail, target)
        except OSError:
            logger.warning(
                "could not write series artwork sidecar",
                extra={"event": "artwork_failed", "path": str(target)},
            )
            return ()
        return (target,)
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
        storage.atomic_copy(thumbnail, thumb)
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
                storage.atomic_copy(thumbnail, target)
            except OSError:
                logger.warning(
                    "could not write folder art",
                    extra={"event": "artwork_failed", "path": str(target)},
                )
                continue
            written.append(target)
    return tuple(written)


def _is_series_layout(settings: Settings, path: Path) -> bool:
    """True when ``path`` is ``<share>/<show>/Season 01/<episode>`` (the plex-series layout)."""
    if path.parent.name != naming.SEASON_DIR:
        return False
    if not storage.is_within(settings.musicvideos_dir, path):
        return False
    show_dir = path.parent.parent
    root = settings.musicvideos_dir.resolve(strict=False)
    if show_dir.resolve(strict=False) == root:
        return False
    return storage.is_within(settings.musicvideos_dir, show_dir)


def write_series_sidecars(
    settings: Settings,
    conn: sqlite3.Connection,
    artist_id: int,
    target: Path,
    meta: Metadata,
    thumbnail: Path | None,
) -> tuple[Path, ...]:
    """Write the full ``plex-series`` sidecar set for one placed episode (C14).

    The one sidecar-set writer shared by download placement, ``nfo-refresh`` and
    ``upgrade-share``: ``<episode stem>.nfo`` (``<episodedetails>``), ``<episode stem>.jpg``
    (episode art), ``<show>/tvshow.nfo``, and when a thumbnail exists and the file is absent
    ``<show>/poster.jpg``, ``<show>/fanart.jpg`` and ``<show>/Season 01/Season01.jpg`` (an
    existing show or season image is never replaced).  Every text file is byte-compared
    through ``_write_if_changed``, so a second identical run returns ``()``.  The per-episode
    writes raise on failure (a per-video NFO failure fails the video job); the show-level
    writes (``tvshow.nfo`` and the three show/season art files) are best-effort: a failure is
    logged as ``show_sidecar_failed`` and the next writer or ``nfo-refresh`` repairs it.
    Nothing is ever deleted, media files are never touched and no network call is made.
    Raises :class:`ValueError` before writing anything when ``target`` is not in the series
    layout.
    """
    if not _is_series_layout(settings, target):
        raise ValueError(f"plex-series sidecars need <share>/<show>/Season 01/<episode>: {target}")
    from vibarr import series  # function-local import: series imports nfo at module level

    written: list[Path] = []
    episode_nfo = target.with_suffix(".nfo")
    if _write_if_changed(episode_nfo, episode_nfo_xml(meta).encode("utf-8")):
        written.append(episode_nfo)
    thumb_bytes: bytes | None = None
    if thumbnail is not None and thumbnail.is_file():
        try:
            thumb_bytes = thumbnail.read_bytes()
        except OSError:
            logger.warning(
                "could not read the episode thumbnail",
                extra={"event": "artwork_failed", "path": str(thumbnail)},
            )
    stem = target.with_suffix("")
    if thumb_bytes is not None:
        episode_art = stem.parent / f"{stem.name}{PLEX_POSTER_SUFFIX}"
        if _write_if_changed(episode_art, thumb_bytes):
            written.append(episode_art)
    show_dir = target.parent.parent
    show_nfo = show_dir / SERIES_SHOW_NFO
    try:
        changed = _write_if_changed(
            show_nfo, show_nfo_xml(series.show_meta(conn, artist_id)).encode("utf-8")
        )
    except OSError as exc:
        _show_sidecar_failed(artist_id, show_nfo, exc)
    else:
        if changed:
            written.append(show_nfo)
    if thumb_bytes is not None:
        for art in (
            show_dir / SERIES_SHOW_POSTER,
            show_dir / SERIES_SHOW_FANART,
            target.parent / SERIES_SEASON_POSTER,
        ):
            if art.exists():
                continue
            try:
                storage.atomic_write(art, thumb_bytes)
            except OSError as exc:
                _show_sidecar_failed(artist_id, art, exc)
                continue
            written.append(art)
    return tuple(written)


def embed_metadata(video_path: Path, meta: Metadata) -> bool:
    """Write title/artist/album/year/track/genre + provenance into the MP4 tags.

    Edits ``video_path`` in place, so callers pass a temp copy, never a placed file.  ``False``
    means the tags were not written and the file may be damaged.
    """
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


def _show_sidecar_failed(artist_id: int, path: Path, exc: OSError) -> None:
    """Log one best-effort show-level sidecar failure; the next writer or nfo-refresh repairs."""
    logger.warning(
        "could not write a show-level sidecar; the next writer or nfo-refresh repairs it",
        extra={
            "event": "show_sidecar_failed",
            "artist_id": artist_id,
            "path": str(path),
            "error_type": type(exc).__name__,
            "error": str(exc)[:500],
        },
    )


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
    Paths outside the share are refused before any read or write.  Under
    ``VIBARR_NFO_PROFILE=plex-series`` the series sidecar set is written for each episode
    (and a share that is still in the flat layout is refused before any write — run
    ``upgrade-share`` first).
    """
    from vibarr import download, series  # function-local import: download imports nfo

    videos = download.obtained_videos(conn)
    if settings.nfo_profile == "plex-series":
        for video in videos:
            if not video.path:
                continue
            path = Path(video.path)
            if storage.is_within(settings.musicvideos_dir, path) and not _is_series_layout(
                settings, path
            ):
                raise RuntimeError(
                    "VIBARR_NFO_PROFILE=plex-series needs the Season 01 layout; run "
                    f"`python -m vibarr.cli upgrade-share` first (offending path: {path})"
                )
    checked = written_count = unchanged = missing = skipped_outside = 0
    for video in videos:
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
        profile = settings.nfo_profile  # this command only ever visits the music-videos share
        if profile == "plex-series":
            if video.episode_number is None:
                series.ensure_episode_number(conn, video)
                video = download.load_video(conn, video.video_id)
            meta = series.placed_metadata(video, path)
            changed = bool(
                write_series_sidecars(
                    settings, conn, video.artist_id, path, meta, _artwork_source(path)
                )
            )
            written_count += 1 if changed else 0
            unchanged += 0 if changed else 1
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
