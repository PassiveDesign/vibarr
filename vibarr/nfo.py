"""Kodi-style musicvideo ``.nfo``, artwork and embedded tags (plan §0.7, §M3.2).

Every placed video gets three sidecars unless ``VIBARR_WRITE_NFO`` is off:

* ``<video stem>.nfo`` — Kodi musicvideo XML beside the file (title, artist, album, year,
  track, director, release date, summary, genres, and the provenance block);
* ``<video stem>-thumb.jpg`` — the upload thumbnail, converted to JPEG by yt-dlp;
* ``poster.jpg`` / ``fanart.jpg`` — **only** in Vibarr-owned global artist folders.  They are
  never written inside an album directory: there they would override the album's own art
  (plan §0.7, ASSUMPTIONS #5).

The same metadata is embedded into the MP4 through ``mutagen`` (title/artist/album/year/track
/genre plus freeform provenance atoms) and served as JSON by the video API, so all three views
agree.  Embedding is best-effort: a tag failure never fails a completed download, it is logged
with the job id and the ``.nfo`` remains the source of truth.
"""

from __future__ import annotations

import logging
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final
from xml.sax.saxutils import escape

from vibarr import storage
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

_URL_RE: Final[re.Pattern[str]] = re.compile(r"https?://\S+")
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


def nfo_xml(meta: Metadata) -> str:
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


def write_nfo(video_path: Path, meta: Metadata) -> Path:
    """Write ``<video stem>.nfo`` beside the video, atomically."""
    target = video_path.with_suffix(".nfo")
    storage.atomic_write(target, nfo_xml(meta))
    return target


def write_artwork(
    video_path: Path,
    thumbnail: Path | None,
    *,
    folder_art: bool,
) -> tuple[Path, ...]:
    """Copy the thumbnail to ``<stem>-thumb.jpg`` and, in an owned folder, the folder art."""
    written: list[Path] = []
    if thumbnail is None or not thumbnail.is_file():
        return ()
    stem = video_path.with_suffix("")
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
