"""String normalisation and the track-matching core (plan §0.5).

``norm()`` is the plan's exact normaliser: NFKD → strip combining marks → casefold → drop
edition/feat noise groups → cut a trailing ``feat.`` clause → punctuation → collapse spaces.

Track matching (M2) works on *normalised* titles only, so it can never depend on case,
diacritics or punctuation.  An upload title carries decoration the track title does not
(``(Official Music Video)``, ``- Audio``, …), so :func:`upload_title_variants` derives the
candidate title strings from the raw upload title — the full title first, then progressively
stripped forms — and every one of them is compared with ``norm(track.title)`` for equality.
That is still equality after the plan's normaliser, never a fuzzy/partial match.

Gates (plan §0.5): a normalised title must be equal *and* ``|video − track| ≤ 25 s``.
Confidence = 0.4 (title) + 0.2 (duration within 10 s) + 0.2 (album title equal) + 0.2 (year
within one).  Below 0.6, or when no candidate passes the gates, the video stays **unlinked**
— a wrong ``-video`` name attaches the video to the wrong song, so the default is always
"no link" plus a human ``relink``.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache

#: ``(...)`` / ``[...]`` groups that carry edition noise, not title identity.
_NOISE_GROUP = re.compile(
    r"[\(\[][^)\]]*(?i:feat|featuring|remaster|edition|deluxe|live|single|version|mix)[^)\]]*[\)\]]"
)
_FEAT_CUT = re.compile(r"(?i)\s(feat|ft|featuring)\.?\s.*$")
_PUNCTUATION = re.compile(r"[^a-z0-9]+")

#: Bracketed decorations an upload adds around the song title (not edition noise).
_VIDEO_DECORATION = re.compile(
    r"(?i)[\(\[]"
    r"(?:(?!\[)[^)\]]*(?:official|lyric|audio|video|visuali[sz]er|clip officiel|\bmv\b|"
    r"\bhq\b|\bhd\b|4k|8k|explicit)[^)\]]*)"
    r"[\)\]]"
)
#: Trailing ``- Official Music Video`` / ``- Audio`` style decoration.
_TRAILING_DECORATION = re.compile(
    r"(?i)\s*[-\u2013\u2014:]\s*"
    r"(?:the\s+)?(?:official\s+)?(?:music\s+|lyric\s+|hd\s+|4k\s+)*"
    r"(?:video|audio|visuali[sz]er|clip(?:\s+officiel)?)\s*$"
)
_TITLE_SEPARATOR = re.compile(r"\s+[-\u2013\u2014]\s+")

#: Default gates from plan §0.5.
DEFAULT_TOLERANCE_S = 25
MIN_CONFIDENCE = 0.6


@lru_cache(maxsize=16384)
def norm(value: str) -> str:
    """NFKD → strip combining marks → casefold → drop noise groups → punctuation → space.

    The “feat.” cut runs after the group removal, exactly as ordered in plan §0.5.
    """
    text = unicodedata.normalize("NFKD", value)
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.casefold()
    text = _NOISE_GROUP.sub(" ", text)
    text = _FEAT_CUT.sub("", text)
    text = _PUNCTUATION.sub(" ", text)
    return " ".join(text.split())


def names_match(left: str, right: str) -> bool:
    """True when two artist/channel names normalise to the same string."""
    normalised_left = norm(left)
    return bool(normalised_left) and normalised_left == norm(right)


def _strip_decorations(raw: str) -> str:
    text = _VIDEO_DECORATION.sub(" ", raw)
    text = _TRAILING_DECORATION.sub("", text)
    return text.strip()


def upload_title_variants(raw: str, artist_name: str | None = None) -> tuple[str, ...]:
    """Normalised title strings to test against ``norm(track.title)``.

    Ordered, de-duplicated, and every entry is a *whole* normalised title — never a
    substring — so a hit is still an exact-equality match:
    the raw title, the title without bracketed/trailing video decoration, the same after the
    ``Artist - `` prefix is removed, and each `` - ``-separated segment with its decoration
    stripped.
    """
    variants: list[str] = []

    def add(text: str) -> None:
        normalised = norm(text)
        if normalised and normalised not in variants:
            variants.append(normalised)

    add(raw)
    add(_strip_decorations(raw))

    segments = [segment.strip() for segment in _TITLE_SEPARATOR.split(raw) if segment.strip()]
    if len(segments) > 1:
        add(_strip_decorations(" ".join(segments[1:])))
        for segment in segments:
            add(_strip_decorations(segment))
    if artist_name and len(segments) > 1 and norm(segments[0]) == norm(artist_name):
        add(_strip_decorations(" ".join(segments[1:])))
    return tuple(variants)


@dataclass(frozen=True, slots=True)
class TrackCandidate:
    """One imported Lidarr track, as matching sees it."""

    track_ref_id: int
    title: str
    album_title: str | None = None
    album_year: int | None = None
    duration_s: float | None = None
    title_variants: tuple[str, ...] = ()

    def normalised_titles(self) -> tuple[str, ...]:
        """``norm(title)`` plus every stored ``title_variants`` entry, normalised."""
        titles = [norm(self.title)]
        for variant in self.title_variants:
            normalised = norm(variant)
            if normalised and normalised not in titles:
                titles.append(normalised)
        return tuple(titles)


@dataclass(frozen=True, slots=True)
class TrackMatch:
    """The outcome of matching one video against one artist's tracks."""

    track_ref_id: int | None
    confidence: float
    version_note: str | None = None

    @property
    def passed_gates(self) -> bool:
        """Title and duration matched a track, even if confidence was too low to link it."""
        return self.track_ref_id is not None or self.confidence > 0.0


def confidence_for(
    track: TrackCandidate,
    *,
    video_duration_s: int | None,
    album_title: str | None = None,
    year: int | None = None,
) -> float:
    """Confidence for an already title-matched track: 0.4 title + duration + album + year."""
    confidence = 0.4
    if (
        track.duration_s is not None
        and video_duration_s is not None
        and abs(float(video_duration_s) - track.duration_s) <= 10
    ):
        confidence += 0.2
    if album_title and track.album_title and norm(album_title) == norm(track.album_title):
        confidence += 0.2
    if year is not None and track.album_year is not None and abs(year - track.album_year) <= 1:
        confidence += 0.2
    return round(confidence, 4)


def match_track(
    *,
    video_title: str,
    video_duration_s: int | None,
    candidates: Sequence[TrackCandidate],
    artist_name: str | None = None,
    album_title: str | None = None,
    year: int | None = None,
    tolerance_s: int = DEFAULT_TOLERANCE_S,
    min_confidence: float = MIN_CONFIDENCE,
) -> TrackMatch:
    """Match one video to one of the artist's tracks; unmatched is a valid, recorded answer.

    A candidate passes the gates when one of its normalised titles equals one of the upload
    title's variants **and** the durations are within ``tolerance_s``.  With several passes
    the closest duration wins and ``version_note`` records why; the runner-up is named.
    """
    variants = upload_title_variants(video_title, artist_name)
    if not variants:
        return TrackMatch(track_ref_id=None, confidence=0.0, version_note="empty title")
    if not candidates:
        return TrackMatch(
            track_ref_id=None, confidence=0.0, version_note="artist has no imported tracks"
        )
    if video_duration_s is None:
        return TrackMatch(
            track_ref_id=None,
            confidence=0.0,
            version_note="video duration unknown; duration gate cannot pass",
        )

    passing: list[tuple[float, float, TrackCandidate]] = []
    for candidate in candidates:
        if not any(title in variants for title in candidate.normalised_titles()):
            continue
        if candidate.duration_s is None:
            continue
        delta = abs(float(video_duration_s) - candidate.duration_s)
        if delta > float(tolerance_s):
            continue
        passing.append(
            (
                delta,
                confidence_for(
                    candidate,
                    video_duration_s=video_duration_s,
                    album_title=album_title,
                    year=year,
                ),
                candidate,
            )
        )

    if not passing:
        return TrackMatch(
            track_ref_id=None,
            confidence=0.0,
            version_note="no title-and-duration gate pass",
        )

    passing.sort(key=lambda item: (item[0], -item[1], item[2].track_ref_id))
    delta, confidence, best = passing[0]
    if confidence < min_confidence:
        return TrackMatch(
            track_ref_id=None,
            confidence=confidence,
            version_note=f"confidence {confidence:.2f} below {min_confidence:.2f}",
        )

    note: str | None = None
    if len(passing) > 1:
        runner_delta = passing[1][0]
        note = (
            f"closest duration won ({delta:.0f} s vs {runner_delta:.0f} s) "
            f"against {len(passing) - 1} title-identical alternate(s)"
        )
    return TrackMatch(track_ref_id=best.track_ref_id, confidence=confidence, version_note=note)


def display_song_title(raw: str, artist_name: str | None = None) -> str:
    """Human-readable song title: decoration and an ``Artist - `` prefix removed.

    Used for the stored ``song_title`` of an *unlinked* video, where there is no track title
    to copy.  Falls back to the raw title when stripping would leave nothing.
    """
    text = _strip_decorations(raw)
    segments = [segment.strip() for segment in _TITLE_SEPARATOR.split(text) if segment.strip()]
    if artist_name and len(segments) > 1 and norm(segments[0]) == norm(artist_name):
        text = " ".join(segments[1:])
    cleaned = text.strip(" -\u2013\u2014")
    return cleaned or raw.strip()


def best_title_match(
    *,
    video_title: str,
    candidates: Sequence[TrackCandidate],
    artist_name: str | None = None,
) -> TrackCandidate | None:
    """The track whose normalised title equals an upload-title variant, duration ignored.

    Used only to *explain a rejection*: when the duration gate refuses to link a video, the
    score still needs the track it was titled like, so rule 4's ``> tolerance`` hard reject can
    fire instead of silently dropping the duration signal (plan §0.5 rule 4 / §0.5 matching).
    """
    variants = upload_title_variants(video_title, artist_name)
    if not variants:
        return None
    matches = [
        candidate
        for candidate in candidates
        if any(title in variants for title in candidate.normalised_titles())
    ]
    if not matches:
        return None
    return min(
        matches,
        key=lambda candidate: (
            candidate.duration_s if candidate.duration_s is not None else float("inf"),
            candidate.track_ref_id,
        ),
    )
