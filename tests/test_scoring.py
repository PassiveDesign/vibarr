"""Scoring: the exact §0.5 table, the hand-scored precision gate and the views-median path.

The corpus in ``tests/fixtures/scoring/cases.json`` is hand-written (invented ids, titles and
channels only).  Every case carries the human ground truth ``is_official`` and the
hand-computed §0.5 result, so this file checks the engine against the written table — not
against itself.
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path

import pytest

from vibarr import scoring
from vibarr.config import Settings
from vibarr.discovery import RawCandidate, candidate_inputs, match_candidate
from vibarr.matching import TrackCandidate
from vibarr.scoring import (
    MEDIAN_MIN_CANDIDATES,
    SIGNALS_VERSION,
    CandidateInputs,
    ScoreWeights,
)

FIXTURE = Path(__file__).parent / "fixtures" / "scoring" / "cases.json"

SIGNAL_KEYS = {
    "version",
    "score",
    "decision",
    "hard_rejects",
    "source_match",
    "channel_role",
    "official_marker",
    "duration",
    "release_year",
    "views",
    "keywords",
    "content_class",
}


def load_corpus() -> list[dict[str, object]]:
    """The hand-scored batches."""
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["batches"]


BATCHES = load_corpus()


def track_candidates(batch: dict[str, object]) -> list[TrackCandidate]:
    """The batch's tracks as the matcher sees them."""
    return [
        TrackCandidate(
            track_ref_id=int(track["track_ref_id"]),
            title=str(track["title"]),
            album_title=track["album_title"],
            album_year=track["album_year"],
            duration_s=track["duration_s"],
            title_variants=tuple(track["title_variants"]),
        )
        for track in batch["tracks"]
    ]


def raw_candidate(case: dict[str, object]) -> RawCandidate:
    """One corpus case as a discovery candidate."""
    return RawCandidate(
        video_id=str(case["video_id"]),
        title=str(case["title"]),
        source=case["source"],
        channel_role=case["channel_role"],
        channel_approved=bool(case.get("channel_approved", True)),
        duration_s=case["duration_s"],
        published_year=case["published_year"],
        views=case["views"],
        album=case["album"],
        year=case["year"],
        imvdb_match=case["source"] == "imvdb",
    )


def evaluate(
    batch: dict[str, object], settings: Settings
) -> list[tuple[dict[str, object], scoring.ScoreResult]]:
    """Run every case of one batch exactly as discovery does."""
    tracks = track_candidates(batch)
    median = scoring.artist_median_views(case["views"] for case in batch["candidates"])
    weights = ScoreWeights.from_settings(settings)
    results: list[tuple[dict[str, object], scoring.ScoreResult]] = []
    for case in batch["candidates"]:
        raw = raw_candidate(case)
        _match, track = match_candidate(raw, tracks, str(batch["artist"]), settings)
        results.append((case, scoring.score(candidate_inputs(raw, track), weights, median)))
    return results


def test_weights_from_settings_are_the_plan_defaults(settings: Settings) -> None:
    assert ScoreWeights.from_settings(settings) == ScoreWeights()


@pytest.mark.parametrize("batch", BATCHES, ids=[str(item["batch_id"]) for item in BATCHES])
def test_every_case_matches_the_hand_computed_table(
    batch: dict[str, object], settings: Settings
) -> None:
    tracks = track_candidates(batch)
    median = scoring.artist_median_views(case["views"] for case in batch["candidates"])
    assert median == batch["artist_median_views"]
    for case, result in evaluate(batch, settings):
        expected = case["expect"]
        raw = raw_candidate(case)
        match, _track = match_candidate(raw, tracks, str(batch["artist"]), settings)
        assert match.track_ref_id == expected["track_ref_id"], case["video_id"]
        assert result.score == expected["score"], case["video_id"]
        assert result.decision == expected["decision"], case["video_id"]
        assert sorted(result.hard_rejects) == sorted(expected["hard_rejects"]), case["video_id"]
        assert result.signals["keywords"]["hits"] == expected["keywords"], case["video_id"]


def test_signals_json_has_the_exact_version_2_shape(settings: Settings) -> None:
    batch = BATCHES[0]
    case, result = evaluate(batch, settings)[0]
    signals = result.signals
    assert set(signals) == SIGNAL_KEYS
    assert signals["version"] == SIGNALS_VERSION == 2
    assert signals["content_class"] is None
    assert set(signals["source_match"]) == {"matched", "via", "points"}
    assert set(signals["channel_role"]) == {"role", "points"}
    assert set(signals["official_marker"]) == {"matched", "points"}
    assert set(signals["duration"]) == {"track_s", "video_s", "delta_s", "band", "points"}
    assert set(signals["release_year"]) == {"album_year", "published_year", "points"}
    assert set(signals["views"]) == {"video_views", "artist_median", "points"}
    assert set(signals["keywords"]) == {"hits", "points"}
    assert signals["score"] == result.score
    assert signals["decision"] == result.decision
    assert signals["duration"]["delta_s"] == case["duration_s"] - 214
    # A stored row explains itself: the points add up to the clamped score.
    subtotal = sum(
        int(signals[key]["points"])  # type: ignore[call-overload]
        for key in (
            "source_match",
            "channel_role",
            "official_marker",
            "duration",
            "release_year",
            "views",
            "keywords",
        )
    )
    assert min(100, max(0, subtotal)) == result.score


def test_auto_accept_precision_on_the_hand_scored_corpus(settings: Settings) -> None:
    """The acceptance number: genuinely official share of the auto-accept bucket."""
    auto: list[dict[str, object]] = []
    for batch in BATCHES:
        for case, result in evaluate(batch, settings):
            if result.decision == "auto":
                auto.append(case)
    assert len(auto) == 14, "the auto-accept denominator is pinned by the corpus"
    official = [case for case in auto if case["is_official"]]
    precision = len(official) / len(auto)
    false_positives = [case["video_id"] for case in auto if not case["is_official"]]
    assert precision >= 0.90, (
        f"auto-accept precision {len(official)}/{len(auto)} = {precision:.3f} "
        f"is below 0.90; false positives: {false_positives}"
    )
    # The one known false positive is documented in the fixture set: an OMV-tagged upload
    # on the artist's own channel that is a fan-made visualiser — no metadata signal
    # distinguishes it from a music video, which is the residual risk of trusting OMV.
    assert false_positives == ["aaaaaaaaaa46"]
    assert precision == pytest.approx(13 / 14)


def test_views_median_uses_median_low_over_stored_rows(settings: Settings) -> None:
    batch = BATCHES[0]
    views = [case["views"] for case in batch["candidates"]]
    known = sorted(value for value in views if value is not None)
    expected_median = statistics.median_low(known)
    assert scoring.artist_median_views(views) == expected_median == 154000
    results = {case["video_id"]: result for case, result in evaluate(batch, settings)}
    for case in batch["candidates"]:
        signal = results[case["video_id"]].signals["views"]
        assert signal["artist_median"] == expected_median
        assert signal["video_views"] == case["views"]
        expected_points = 5 if case["views"] is not None and case["views"] >= expected_median else 0
        assert signal["points"] == expected_points


def test_views_signal_is_null_shaped_under_the_quorum(settings: Settings) -> None:
    under_quorum = next(batch for batch in BATCHES if batch["artist_median_views"] is None)
    assert (
        len([case for case in under_quorum["candidates"] if case["views"] is not None])
        < MEDIAN_MIN_CANDIDATES
    )
    for case, result in evaluate(under_quorum, settings):
        signal = result.signals["views"]
        assert signal["artist_median"] is None
        assert signal["points"] == 0
        assert signal["video_views"] == case["views"]


def test_views_signal_is_null_shaped_for_an_unknown_count(settings: Settings) -> None:
    batch = BATCHES[0]
    results = {case["video_id"]: result for case, result in evaluate(batch, settings)}
    unknown = next(case for case in batch["candidates"] if case["views"] is None)
    signal = results[unknown["video_id"]].signals["views"]
    assert signal["video_views"] is None
    assert signal["points"] == 0
    assert signal["artist_median"] == 154000


def test_scores_are_reproducible_from_stored_rows_alone(settings: Settings) -> None:
    """A stored row re-scores identically from its own views and the batch median."""
    weights = ScoreWeights.from_settings(settings)
    for batch in BATCHES:
        stored_views = [case["views"] for case in batch["candidates"]]
        median = scoring.artist_median_views(stored_views)
        assert median == batch["artist_median_views"]
        for case, result in evaluate(batch, settings):
            raw = raw_candidate(case)
            _match, track = match_candidate(
                raw, track_candidates(batch), str(batch["artist"]), settings
            )
            again = scoring.score(candidate_inputs(raw, track), weights, median)
            assert again.signals == result.signals
            assert again.score == result.score
            assert again.decision == result.decision
            assert result.signals["views"]["artist_median"] == median


def test_hard_rejects_win_even_with_catalogue_signals() -> None:
    weights = ScoreWeights()
    perfect = CandidateInputs(
        title="Artist One - Song One (Official Music Video)",
        source="ytmusic_omv",
        channel_role="topic",
        duration_s=214,
        track_duration_s=214,
        album_year=2010,
        published_year=2010,
        views=10_000_000,
    )
    result = scoring.score(perfect, weights, 1_000_000)
    assert result.score == 85  # 40 + 0 (topic is not trusted) + 15 + 20 + 5 + 5
    assert result.decision == "rejected"
    assert "role_topic" in result.hard_rejects


def test_duration_ceiling_rejects_unless_extended() -> None:
    weights = ScoreWeights()
    base = CandidateInputs(
        title="Artist One - Song One",
        source="channel_enum",
        channel_role="official",
        duration_s=260,
        track_duration_s=200,
    )
    rejected = scoring.score(base, weights, None)
    assert rejected.hard_rejects == ("duration_exceeded",)
    extended = scoring.score(
        CandidateInputs(
            title="Artist One - Song One (Extended)",
            source="channel_enum",
            channel_role="official",
            duration_s=260,
            track_duration_s=200,
        ),
        weights,
        None,
    )
    assert extended.hard_rejects == ()
    assert extended.signals["duration"]["band"] == 0
    assert extended.signals["duration"]["points"] == 0


def test_force_pending_keeps_a_perfect_search_row_in_review() -> None:
    weights = ScoreWeights()
    inputs = CandidateInputs(
        title="Artist One - Song One (Official Music Video)",
        source="search",
        channel_role="official",
        duration_s=214,
        track_duration_s=214,
        album_year=2010,
        published_year=2010,
        views=10_000_000,
        force_pending=True,
    )
    result = scoring.score(inputs, weights, 1_000_000)
    assert result.score == 65  # 0 (search is not a catalogue source) + 20 + 15 + 20 + 5 + 5
    assert result.decision == "pending"


def test_weights_are_configurable() -> None:
    inputs = CandidateInputs(
        title="Artist One - Song One (Official Music Video)",
        source="ytmusic_omv",
        channel_role="official",
        duration_s=214,
        track_duration_s=214,
        album_year=2010,
        published_year=2010,
        views=10_000_000,
    )
    assert scoring.score(inputs, ScoreWeights(), 1_000_000).score == 100
    no_source = scoring.score(inputs, ScoreWeights(source=0), 1_000_000)
    assert no_source.score == 65
    assert no_source.signals["source_match"]["matched"]
    assert no_source.signals["source_match"]["points"] == 0
    no_penalty = scoring.score(
        CandidateInputs(
            title="Artist One - Song One (Live)",
            source="channel_enum",
            channel_role="official",
            duration_s=214,
            track_duration_s=214,
        ),
        ScoreWeights(keyword_penalty=0),
        None,
    )
    assert no_penalty.signals["keywords"]["hits"] == ["live"]
    assert no_penalty.signals["keywords"]["points"] == 0


def test_score_is_clamped_to_the_briefs_zero_to_one_hundred_scale() -> None:
    weights = ScoreWeights()
    inputs = CandidateInputs(
        title="Artist One - Song One (Official Music Video)",
        source="ytmusic_omv",
        imvdb_match=True,  # OR, never stacked
        channel_role="official",
        duration_s=214,
        track_duration_s=214,
        album_year=2010,
        published_year=2010,
        views=10_000_000,
    )
    result = scoring.score(inputs, weights, 1_000_000)
    assert result.score == 100
    assert result.signals["source_match"]["via"] == "ytmusic_omv"
    assert result.signals["source_match"]["points"] == 40


def test_keyword_penalties_stack() -> None:
    weights = ScoreWeights()
    inputs = CandidateInputs(
        title="Artist One - Song One (AI Cover) (Official Video)",
        source="channel_enum",
        channel_role="official",
        duration_s=214,
        track_duration_s=214,
    )
    result = scoring.score(inputs, weights, None)
    assert result.signals["keywords"]["hits"] == ["cover", "ai"]
    assert result.signals["keywords"]["points"] == -80
    assert result.score == 0
    assert result.decision == "rejected"
