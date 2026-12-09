"""Track matching: normalisation, the title + duration gates and "never guess silently"."""

from __future__ import annotations

from vibarr.matching import (
    TrackCandidate,
    best_title_match,
    confidence_for,
    display_song_title,
    match_track,
    names_match,
    norm,
    upload_title_variants,
)


def candidate(
    track_ref_id: int = 1,
    title: str = "Song One",
    *,
    duration_s: float | None = 214.0,
    album_title: str | None = "Album One",
    album_year: int | None = 2010,
    title_variants: tuple[str, ...] = (),
) -> TrackCandidate:
    return TrackCandidate(
        track_ref_id=track_ref_id,
        title=title,
        album_title=album_title,
        album_year=album_year,
        duration_s=duration_s,
        title_variants=title_variants,
    )


def test_norm_strips_case_diacritics_punctuation_and_edition_noise() -> None:
    assert norm("Beyoncé — Déjà Vu (Remastered 2006)") == "beyonce deja vu"
    assert norm("Song (feat. Guest)") == "song"
    assert norm("Song (Live at Wembley)") == "song"
    assert norm("Song - Live at Wembley") == "song live at wembley"
    assert norm("  SONG!!!  ") == "song"
    assert names_match("Sigur Rós", "sigur ros")


def test_upload_title_variants_remove_video_decoration_and_artist_prefix() -> None:
    variants = upload_title_variants("Artist One - Song One (Official Music Video)", "Artist One")
    assert "song one" in variants
    assert "artist one song one" in variants
    bracketed = upload_title_variants("Artist One - Song Two [Official Video]", "Artist One")
    assert "song two" in bracketed
    trailing = upload_title_variants("Artist One - Song Three - Official Audio", "Artist One")
    assert "song three" in trailing


def test_display_song_title_cleans_the_upload_title() -> None:
    assert (
        display_song_title("Artist One - Song One (Official Music Video)", "Artist One")
        == "Song One"
    )
    assert display_song_title("Song Two [Official Video]") == "Song Two"


def test_exact_title_and_duration_links() -> None:
    match = match_track(
        video_title="Artist One - Song One (Official Music Video)",
        video_duration_s=212,
        candidates=[candidate()],
        artist_name="Artist One",
        album_title="Album One",
        year=2010,
    )
    assert match.track_ref_id == 1
    assert match.confidence == 1.0


def test_duration_gate_refuses_a_far_off_video() -> None:
    match = match_track(
        video_title="Artist One - Song One (Official Video)",
        video_duration_s=300,
        candidates=[candidate()],
        artist_name="Artist One",
    )
    assert match.track_ref_id is None
    assert match.version_note == "no title-and-duration gate pass"


def test_unknown_video_duration_is_unlinked() -> None:
    match = match_track(
        video_title="Artist One - Song One",
        video_duration_s=None,
        candidates=[candidate()],
        artist_name="Artist One",
    )
    assert match.track_ref_id is None
    assert match.version_note is not None
    assert "duration" in match.version_note


def test_confidence_below_the_floor_leaves_the_video_unlinked() -> None:
    """Title match alone (duration 12 s off, no album/year corroboration) = 0.4 < 0.6."""
    match = match_track(
        video_title="Artist One - Song One",
        video_duration_s=226,
        candidates=[candidate(album_title=None, album_year=None)],
        artist_name="Artist One",
        album_title=None,
        year=None,
    )
    assert match.track_ref_id is None
    assert match.confidence == 0.4
    assert match.version_note is not None


def test_multiple_versions_pick_the_closest_duration_and_record_the_runner_up() -> None:
    match = match_track(
        video_title="Artist Four - Same Name (Official Music Video)",
        video_duration_s=201,
        candidates=[
            candidate(1, "Same Name", duration_s=200.0, album_title=None, album_year=None),
            candidate(2, "Same Name", duration_s=202.0, album_title=None, album_year=None),
        ],
        artist_name="Artist Four",
    )
    assert match.track_ref_id in {1, 2}
    assert match.version_note is not None
    assert "closest duration won" in match.version_note


def test_stored_title_variants_are_tried() -> None:
    match = match_track(
        video_title="Artist Twelve - Echoes (Reprise)",
        video_duration_s=260,
        candidates=[candidate(7, "Echoes", duration_s=260.0, title_variants=("Echoes (Reprise)",))],
        artist_name="Artist Twelve",
    )
    assert match.track_ref_id == 7


def test_no_candidates_and_empty_titles_are_unlinked() -> None:
    assert (
        match_track(
            video_title="Artist One - Song One", video_duration_s=214, candidates=[]
        ).version_note
        == "artist has no imported tracks"
    )
    assert match_track(video_title="", video_duration_s=214, candidates=[candidate()]).version_note


def test_best_title_match_explains_a_duration_rejection() -> None:
    track = best_title_match(
        video_title="Artist One - Song One (Official Video)",
        candidates=[candidate()],
        artist_name="Artist One",
    )
    assert track is not None
    assert track.track_ref_id == 1
    assert (
        best_title_match(
            video_title="Artist One - Something Else",
            candidates=[candidate()],
            artist_name="Artist One",
        )
        is None
    )


def test_confidence_for_an_explicit_relink() -> None:
    track = candidate()
    assert confidence_for(track, video_duration_s=214, album_title="Album One", year=2010) == 1.0
    assert confidence_for(track, video_duration_s=None, album_title=None, year=None) == 0.4
