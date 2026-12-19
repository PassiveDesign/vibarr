"""Plex-legal file naming — one sanitiser, one token map, every storage mode (plan §0.7).

Everything that ends up in a Plex library filename passes through :func:`sanitise`.  The
Plex content-type token is emitted **explicitly** on every *inline* file, mapped 1:1 from
the app's content types; inline names reuse the exact track filename Lidarr reported —
never a value re-derived from a rename template — so a video lands beside its audio file
with the same prefix (``Artist - Album - 01 - Title`` + `` - Title-video.mp4``).

Files stored in the **music-videos share** (global mode and the stored file in symlink
mode) carry **no type token** at all: ``<Artist> - <Song>.mp4``.  A Movies-type Plex
library (e.g. the Plex NFO Movie agent) treats a trailing music-video type token such as
``-video`` as a local-extra suffix, so the file would be attached as an extra or dropped
instead of indexed as a library item; the content type lives in the NFO and tags.

Under ``VIBARR_NFO_PROFILE=plex-series`` the share is written for Plex's TV scanner
(``<ShowName>/Season NN/<ShowName> – sXXeYY – Optional_Info.ext``, findings §V6-2.1):
``<Artist>/Season 01/<Artist> - S01E01 - <Song>.mp4``.  The 200-character cap applies to
the whole episode stem (the ``<Artist> - S01E01`` prefix is never truncated); inline names
are unchanged.

The 200-character cap truncates **only** the descriptive portion (the cleaned song title):
the track prefix and (inline) the type token are never truncated, because both are
load-bearing — one for Plex's track association, one for the content-type contract.  A
share name has no token, so its cap is measured without one.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Final, get_args

from vibarr.models import ContentType

#: Characters stripped from every generated name component (plan §0.7).
FORBIDDEN_CHARS: Final[str] = '/:*?"<>|'

#: Hard cap on a generated filename, measured before the ``.mp4`` extension (plan §0.7).
MAX_FILENAME_CHARS: Final[int] = 200

#: ``content_type`` → Plex filename token.  One-to-one, used by inline names; the
#: music-videos share omits every token (Plex movie libraries treat a trailing type token
#: as a local-extra suffix).
CONTENT_TOKENS: Final[dict[str, str]] = {
    "music_video": "-video",
    "live": "-live",
    "lyrics": "-lyrics",
    "concert": "-concert",
    "interview": "-interview",
    "behind_the_scenes": "-behindthescenes",
}

#: Every Plex music-video type token, longest first — stripped from old share names by the
#: upgrade command.
SHARE_TOKENS: Final[tuple[str, ...]] = tuple(sorted(CONTENT_TOKENS.values(), key=len, reverse=True))

#: Separator between the track prefix / artist and the descriptive title.
SEP: Final[str] = " - "

#: The one season a plex-series show has (findings §V6-2.1: the English word "Season" + two digits).
SEASON_NUMBER: Final[int] = 1
#: The season folder under each show folder.
SEASON_DIR: Final[str] = "Season 01"

#: Content-type detection order (plan §0.7).  First match wins.
INTERVIEW_RE: Final[re.Pattern[str]] = re.compile(r"interview", re.IGNORECASE)
BEHIND_THE_SCENES_RE: Final[re.Pattern[str]] = re.compile(r"behind the scenes|\bbts\b", re.I)
CONCERT_RE: Final[re.Pattern[str]] = re.compile(r"\bconcert\b|\blive from\b|\blive at\b", re.I)
LIVE_RE: Final[re.Pattern[str]] = re.compile(r"\blive\b", re.IGNORECASE)
LYRICS_RE: Final[re.Pattern[str]] = re.compile(r"lyric", re.IGNORECASE)

_WHITESPACE_RE: Final[re.Pattern[str]] = re.compile(r"\s+")


def sanitise(value: str) -> str:
    """Replace every forbidden character with a space, collapse runs, strip dots/spaces.

    Applied to every generated component (artist, song title).  The track prefix is *not*
    passed through this function: it is reused verbatim from the imported filename.
    """
    cleaned = value
    for char in FORBIDDEN_CHARS:
        cleaned = cleaned.replace(char, " ")
    cleaned = _WHITESPACE_RE.sub(" ", cleaned)
    return cleaned.strip(" .")


def token_for(content_type: ContentType) -> str:
    """The Plex filename token for ``content_type``; unknown types are a programming error."""
    token = CONTENT_TOKENS.get(content_type)
    if token is None:
        raise ValueError(f"unknown content type {content_type!r}")
    return token


def detect_content_type(title: str) -> ContentType:
    """Classify a raw upload title (plan §0.7 adjacency rules)."""
    if INTERVIEW_RE.search(title):
        return "interview"
    if BEHIND_THE_SCENES_RE.search(title):
        return "behind_the_scenes"
    if CONCERT_RE.search(title):
        return "concert"
    if LIVE_RE.search(title):
        return "live"
    if LYRICS_RE.search(title):
        return "lyrics"
    return "music_video"


def track_prefix(filename: str) -> str:
    """The exact track filename without its audio extension (never re-derived)."""
    return Path(filename).stem


def _cap(prefix: str, descriptive: str, token: str) -> str:
    """Truncate ``descriptive`` so the name stays within :data:`MAX_FILENAME_CHARS`."""
    room = MAX_FILENAME_CHARS - len(prefix) - len(SEP) - len(token)
    if room < 1:
        # The prefix alone is at/over budget: never truncate it, keep one descriptive char.
        room = 1
    clipped = descriptive[:room].rstrip(" .")
    return clipped or "video"


def global_filename(artist_name: str, song_title: str, content_type: ContentType) -> str:
    """``<Artist> - <Song>.mp4`` — the music-videos-share name (no Plex type token)."""
    token_for(content_type)  # unknown content types stay a programming error
    artist = sanitise(artist_name) or "Unknown Artist"
    descriptive = sanitise(song_title) or "Untitled"
    capped = _cap(artist, descriptive, "")
    return f"{artist}{SEP}{capped}.mp4"


def show_dirname(artist_name: str) -> str:
    """``<sanitised artist>`` — the show folder name (``Unknown`` for an empty name)."""
    return sanitise(artist_name) or "Unknown"


def episode_token(episode_number: int) -> str:
    """``S01E01`` — the Season 01 episode token for ``episode_number`` (Plex's ``sXXeYY`` rule)."""
    if episode_number < 1:
        raise ValueError(f"episode number must be >= 1, got {episode_number}")
    return f"S{SEASON_NUMBER:02d}E{episode_number:02d}"


def episode_filename(
    artist_name: str, song_title: str, content_type: ContentType, episode_number: int
) -> str:
    """``<Artist> - S01E01 - <Song>.mp4`` — the plex-series episode name (findings §V6-2.1)."""
    token_for(content_type)  # unknown content types stay a programming error
    artist = sanitise(artist_name) or "Unknown Artist"
    descriptive = sanitise(song_title) or "Untitled"
    prefix = f"{artist}{SEP}{episode_token(episode_number)}"
    capped = _cap(prefix, descriptive, "")
    return f"{prefix}{SEP}{capped}.mp4"


def inline_filename(prefix: str, song_title: str, content_type: ContentType) -> str:
    """``<exact track prefix> - <Song><token>.mp4`` — the inline layout's name."""
    token = token_for(content_type)
    descriptive = sanitise(song_title) or "Untitled"
    capped = _cap(prefix, descriptive, token)
    return f"{prefix}{SEP}{capped}{token}.mp4"


def build_filename(
    mode: str,
    track_filename: str | None,
    artist_name: str,
    song_title: str,
    content_type: ContentType,
) -> str:
    """Filename for ``mode``; ``track_filename`` is the exact imported basename or ``None``.

    ``inline`` and ``symlink`` use the track prefix when a track is linked; without one they
    fall back to the tokenless share name (the caller records ``status='unlinked'`` and an
    event).
    """
    if mode in {"inline", "symlink"} and track_filename:
        return inline_filename(track_prefix(track_filename), song_title, content_type)
    return global_filename(artist_name, song_title, content_type)


def trailing_share_token(stem: str) -> str | None:
    """The trailing Plex music-video type token on a share stem (case-sensitive), or ``None``."""
    for token in SHARE_TOKENS:
        if stem.endswith(token):
            return token
    return None


def strip_share_token(stem: str) -> str:
    """``stem`` without its trailing Plex music-video type token; unchanged when there is none."""
    token = trailing_share_token(stem)
    if token is None:
        return stem
    return stem[: -len(token)].rstrip()


def content_types() -> tuple[str, ...]:
    """Every supported content type (the 1:1 map's domain), for assertions and docs."""
    return tuple(get_args(ContentType))
