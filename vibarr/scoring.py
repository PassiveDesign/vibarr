"""The explainable 0–100 scoring engine (plan §0.5).

Pure functions only: no I/O, no database, no network.  Every weight, threshold and keyword
comes from :class:`ScoreWeights`, and the result records the contribution of *each* rule in
``signals_json`` (version 2, which adds ``content_class``) so a stored score can always be
explained and re-computed from stored rows alone.

Rules, in the plan's exact order:

1. ``source_match`` — ``ytmusic_omv`` **or** an IMVDb primary-source match (OR, never
   stacked) ⇒ ``+W_SOURCE``.
2. ``channel_role`` — ``official`` / ``vevo`` / ``label`` ⇒ ``+W_CHANNEL_ROLE``;
   ``topic`` ⇒ hard reject (audio-only).
3. ``official_marker`` — the first ``Official (Music) Video`` / ``Clip officiel`` / ``MV``
   in the raw title ⇒ ``+W_OFFICIAL_MARKER``.
4. ``duration`` — ±5 s / ±10 s / ±15 s ⇒ +20 / +12 / +5; beyond the configured tolerance
   (default ±25 s) ⇒ hard reject unless the title says ``extended``.
5. ``release_year`` — |published year − album year| ≤ 1 ⇒ ``+W_RELEASE_YEAR``.
6. ``views`` — at/above the artist's batch median (``median_low``, ≥ 3 candidates with a
   known count) ⇒ ``+W_VIEWS``; otherwise the null shape, zero points.
7. ``keywords`` — every distinct hit of the configured keyword list ⇒
   ``−W_KEYWORD_PENALTY`` each, stacking.

``score`` is clamped to 0–100.  A hard reject always wins.  Otherwise the band decides:
``≥ auto_accept`` ⇒ ``auto``; ``≥ review_min`` ⇒ ``pending`` (review queue); else
``rejected``.  ``force_pending`` (search-sourced rows, unapproved inferred channels) keeps a
row in the review queue however high it scores — the brief's "always score-gated and
reviewed".
"""

from __future__ import annotations

import re
import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, TypedDict

from vibarr.config import DEFAULT_SCORE_KEYWORDS
from vibarr.models import CandidateSource, ChannelRole

if TYPE_CHECKING:
    from vibarr.config import Settings

#: ``signals_json`` shape version — tests assert on these exact keys.
SIGNALS_VERSION = 2

#: Candidates with a known view count needed before a batch median is trusted (plan §0.5).
MEDIAN_MIN_CANDIDATES = 3

Decision = Literal["auto", "pending", "rejected"]

#: Channel roles that earn ``W_CHANNEL_ROLE`` — a catalogue-shaped channel.
TRUSTED_ROLES: frozenset[str] = frozenset({"official", "vevo", "label"})

#: First official-video marker in the raw upload title (plan §0.5 rule 3).
OFFICIAL_MARKER_RE = re.compile(r"(?i)(official (music )?video|clip officiel|\bmv\b)")

#: An extended cut legitimately runs past the duration ceiling (plan §0.5 rule 4).
EXTENDED_RE = re.compile(r"(?i)extended")


class SourceMatchSignal(TypedDict):
    """Rule 1: catalogue provenance."""

    matched: bool
    via: str | None
    points: int


class ChannelRoleSignal(TypedDict):
    """Rule 2: the uploading channel's role."""

    role: str | None
    points: int


class OfficialMarkerSignal(TypedDict):
    """Rule 3: an official marker phrase in the title."""

    matched: str | None
    points: int


class DurationSignal(TypedDict):
    """Rule 4: video length against the matched track's length."""

    track_s: int | None
    video_s: int | None
    delta_s: int | None
    band: int
    points: int


class ReleaseYearSignal(TypedDict):
    """Rule 5: publication year against the album year."""

    album_year: int | None
    published_year: int | None
    points: int


class ViewsSignal(TypedDict):
    """Rule 6: view count against the artist's batch median."""

    video_views: int | None
    artist_median: int | None
    points: int


class KeywordsSignal(TypedDict):
    """Rule 7: penalised words in the raw title."""

    hits: list[str]
    points: int


class SignalsV2(TypedDict):
    """The one ``signals_json`` shape shared by ``candidate`` and ``video`` (plan §0.5)."""

    version: int
    score: int
    decision: str
    hard_rejects: list[str]
    source_match: SourceMatchSignal
    channel_role: ChannelRoleSignal
    official_marker: OfficialMarkerSignal
    duration: DurationSignal
    release_year: ReleaseYearSignal
    views: ViewsSignal
    keywords: KeywordsSignal
    content_class: str | None


@dataclass(frozen=True, slots=True)
class ScoreWeights:
    """Every tunable number in the engine (defaults are plan §0.4 / §0.5)."""

    source: int = 40
    channel_role: int = 20
    official_marker: int = 15
    duration_5: int = 20
    duration_10: int = 12
    duration_15: int = 5
    release_year: int = 5
    views: int = 5
    keyword_penalty: int = 40
    keywords: tuple[str, ...] = DEFAULT_SCORE_KEYWORDS
    auto_accept: int = 80
    review_min: int = 50
    duration_tolerance_s: int = 25

    @classmethod
    def from_settings(cls, settings: Settings) -> ScoreWeights:
        """Build the weights from validated settings — no other source of truth."""
        return cls(
            source=settings.score_w_source,
            channel_role=settings.score_w_channel_role,
            official_marker=settings.score_w_official_marker,
            duration_5=settings.score_w_duration_5,
            duration_10=settings.score_w_duration_10,
            duration_15=settings.score_w_duration_15,
            release_year=settings.score_w_release_year,
            views=settings.score_w_views,
            keyword_penalty=settings.score_keyword_penalty,
            keywords=settings.score_keywords,
            auto_accept=settings.score_auto_accept,
            review_min=settings.score_review_min,
            duration_tolerance_s=settings.duration_tolerance_s,
        )


@dataclass(frozen=True, slots=True)
class CandidateInputs:
    """One candidate's raw facts — everything :func:`score` is allowed to look at."""

    title: str
    source: CandidateSource
    channel_role: ChannelRole | None = None
    duration_s: int | None = None
    track_duration_s: int | None = None
    album_year: int | None = None
    published_year: int | None = None
    views: int | None = None
    imvdb_match: bool = False
    force_pending: bool = False


@dataclass(frozen=True, slots=True)
class ScoreResult:
    """Score, decision band and the full per-rule breakdown."""

    score: int
    decision: Decision
    signals: SignalsV2
    hard_rejects: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        """The score result as plain JSON-ready data."""
        return {
            "score": self.score,
            "decision": self.decision,
            "hard_rejects": list(self.hard_rejects),
            "signals": dict(self.signals),
        }


def artist_median_views(views: Iterable[int | None]) -> int | None:
    """``median_low`` over the known counts, or ``None`` under the 3-candidate quorum."""
    known = [count for count in views if count is not None]
    if len(known) < MEDIAN_MIN_CANDIDATES:
        return None
    return int(statistics.median_low(known))


def keyword_hits(title: str, keywords: Sequence[str]) -> tuple[str, ...]:
    """Distinct configured keywords present in ``title`` (word-boundary, case-insensitive)."""
    hits: list[str] = []
    for keyword in keywords:
        pattern = re.compile(r"(?i)(?:^|[^a-z0-9])" + re.escape(keyword) + r"(?:[^a-z0-9]|$)")
        if pattern.search(title):
            hits.append(keyword)
    return tuple(hits)


def score(
    inputs: CandidateInputs,
    weights: ScoreWeights,
    artist_median_views: int | None,
) -> ScoreResult:
    """Score one candidate exactly per plan §0.5.

    ``artist_median_views`` is supplied by the caller (discovery assembles the artist's whole
    sweep batch first), which keeps this function pure and the stored score reproducible.
    """
    hard_rejects: list[str] = []

    # Rule 1 — source match (OR, never stacked).
    if inputs.source == "ytmusic_omv":
        source_via: str | None = "ytmusic_omv"
    elif inputs.imvdb_match:
        source_via = "imvdb"
    else:
        source_via = None
    source_points = weights.source if source_via is not None else 0

    # Rule 2 — channel role.
    role = inputs.channel_role
    if role == "topic":
        hard_rejects.append("role_topic")
    role_points = weights.channel_role if role in TRUSTED_ROLES else 0

    # Rule 3 — official marker in the raw title (first match only).
    marker = OFFICIAL_MARKER_RE.search(inputs.title)
    marker_text = marker.group(1) if marker is not None else None
    marker_points = weights.official_marker if marker_text is not None else 0

    # Rule 4 — duration band, with the ±tolerance hard ceiling.
    delta_s: int | None = None
    band = 0
    duration_points = 0
    if inputs.duration_s is not None and inputs.track_duration_s is not None:
        delta_s = inputs.duration_s - inputs.track_duration_s
        magnitude = abs(delta_s)
        if magnitude > weights.duration_tolerance_s and not EXTENDED_RE.search(inputs.title):
            hard_rejects.append("duration_exceeded")
        if magnitude <= 5:
            band, duration_points = 5, weights.duration_5
        elif magnitude <= 10:
            band, duration_points = 10, weights.duration_10
        elif magnitude <= 15:
            band, duration_points = 15, weights.duration_15

    # Rule 5 — release year within one year of the album.
    year_points = 0
    if (
        inputs.album_year is not None
        and inputs.published_year is not None
        and abs(inputs.published_year - inputs.album_year) <= 1
    ):
        year_points = weights.release_year

    # Rule 6 — views against the artist's batch median (null shape when unknown).
    views_points = 0
    if (
        inputs.views is not None
        and artist_median_views is not None
        and inputs.views >= artist_median_views
    ):
        views_points = weights.views

    # Rule 7 — penalised keywords, stacking.
    hits = keyword_hits(inputs.title, weights.keywords)
    keyword_points = -weights.keyword_penalty * len(hits)

    total = (
        source_points
        + role_points
        + marker_points
        + duration_points
        + year_points
        + views_points
        + keyword_points
    )
    final_score = max(0, min(100, total))

    if hard_rejects:
        decision: Decision = "rejected"
    elif inputs.force_pending:
        decision = "pending"
    elif final_score >= weights.auto_accept:
        decision = "auto"
    elif final_score >= weights.review_min:
        decision = "pending"
    else:
        decision = "rejected"

    signals: SignalsV2 = {
        "version": SIGNALS_VERSION,
        "score": final_score,
        "decision": decision,
        "hard_rejects": list(hard_rejects),
        "source_match": {
            "matched": source_via is not None,
            "via": source_via,
            "points": source_points,
        },
        "channel_role": {"role": role, "points": role_points},
        "official_marker": {"matched": marker_text, "points": marker_points},
        "duration": {
            "track_s": inputs.track_duration_s,
            "video_s": inputs.duration_s,
            "delta_s": delta_s,
            "band": band,
            "points": duration_points,
        },
        "release_year": {
            "album_year": inputs.album_year,
            "published_year": inputs.published_year,
            "points": year_points,
        },
        "views": {
            "video_views": inputs.views,
            "artist_median": artist_median_views,
            "points": views_points,
        },
        "keywords": {"hits": list(hits), "points": keyword_points},
        "content_class": None,
    }
    return ScoreResult(
        score=final_score,
        decision=decision,
        signals=signals,
        hard_rejects=tuple(hard_rejects),
    )
