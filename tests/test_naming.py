"""Name-builder tests: the sanitizer, the 1:1 token map, the exact prefix and the 200-cap."""

from __future__ import annotations

import pytest

from vibarr import naming
from vibarr.models import ContentType

TRACK = "Artist One - Album One - 01 - Song One.flac"


def test_sanitise_replaces_forbidden_characters_and_collapses_whitespace() -> None:
    assert naming.sanitise('AC/DC: Back*in?Black "Live" <cut> |mix|') == (
        "AC DC Back in Black Live cut mix"
    )
    assert naming.sanitise("  spaced   out  ") == "spaced out"
    assert naming.sanitise("trailing dots...") == "trailing dots"
    assert naming.sanitise("...") == ""


def test_token_map_is_one_to_one_and_complete() -> None:
    tokens = {naming.token_for(content_type) for content_type in naming.content_types()}
    assert len(tokens) == len(naming.content_types())
    assert naming.CONTENT_TOKENS == {
        "music_video": "-video",
        "live": "-live",
        "lyrics": "-lyrics",
        "concert": "-concert",
        "interview": "-interview",
        "behind_the_scenes": "-behindthescenes",
    }


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Artist One - Song One (Official Video)", "music_video"),
        ("Artist One - Song One (Live at Wembley)", "concert"),
        ("Artist One - Song One (Live)", "live"),
        ("Artist One - Song One (Official Lyric Video)", "lyrics"),
        ("Artist One - Song One (Interview)", "interview"),
        ("Artist One - Song One (Behind the Scenes)", "behind_the_scenes"),
        ("Artist One - Song One (BTS)", "behind_the_scenes"),
    ],
)
def test_detect_content_type(title: str, expected: str) -> None:
    assert naming.detect_content_type(title) == expected


def test_inline_filename_keeps_the_exact_track_prefix() -> None:
    filename = naming.build_filename("inline", TRACK, "Artist One", "Song One", "music_video")
    assert filename == "Artist One - Album One - 01 - Song One - Song One-video.mp4"
    assert filename.startswith(naming.track_prefix(TRACK) + " - ")


def test_inline_prefix_is_not_sanitised_even_when_it_contains_forbidden_characters() -> None:
    filename = naming.build_filename("inline", "AC-DC - Mix:One.flac", "AC/DC", "Mix", "live")
    assert filename == "AC-DC - Mix:One - Mix-live.mp4"


def test_global_filename_uses_the_artist_song_shape() -> None:
    assert (
        naming.global_filename("AC/DC", 'Back: in "Black"', "music_video")
        == "AC DC - Back in Black.mp4"
    )


def test_symlink_mode_names_the_link_inline_and_falls_back_without_a_track() -> None:
    assert naming.build_filename("symlink", TRACK, "Artist One", "Song One", "lyrics") == (
        "Artist One - Album One - 01 - Song One - Song One-lyrics.mp4"
    )
    assert naming.build_filename("symlink", None, "Artist One", "Song One", "lyrics") == (
        "Artist One - Song One.mp4"
    )


def test_two_hundred_character_cap_truncates_only_the_descriptive_portion() -> None:
    long_song = "Song " * 80
    filename = naming.build_filename("inline", TRACK, "Artist One", long_song, "music_video")
    prefix = naming.track_prefix(TRACK)
    token = "-video"
    without_extension = filename[: -len(".mp4")]
    assert len(without_extension) <= naming.MAX_FILENAME_CHARS
    assert without_extension.startswith(prefix + " - ")
    assert without_extension.endswith(token)
    # Truncation happens in the descriptive window and nowhere else: the room left after the
    # prefix and the token is exactly what the descriptive portion occupies.
    descriptive = without_extension[len(prefix) + len(" - ") : -len(token)]
    assert len(descriptive) == naming.MAX_FILENAME_CHARS - len(prefix) - len(" - ") - len(token)


def test_global_cap_applies_to_the_artist_song_shape() -> None:
    filename = naming.global_filename("Artist One", "Title " * 60, "concert")
    assert filename.endswith(".mp4")
    assert not filename.endswith("-concert.mp4")
    assert filename.startswith("Artist One - ")
    stem = filename[: -len(".mp4")]
    assert len(stem) == naming.MAX_FILENAME_CHARS
    descriptive = stem[len("Artist One") + len(naming.SEP) :]
    assert len(descriptive) == naming.MAX_FILENAME_CHARS - len("Artist One") - len(naming.SEP)


def test_unknown_content_type_is_rejected() -> None:
    with pytest.raises(ValueError):
        naming.token_for("podcast")  # type: ignore[arg-type]


def test_every_content_type_produces_a_filename_with_its_own_token() -> None:
    for content_type in naming.content_types():
        typed = content_type
        assert isinstance(typed, str)
        filename = naming.build_filename(
            "inline",
            TRACK,
            "Artist One",
            "Song One",
            typed,  # type: ignore[arg-type]
        )
        assert filename.endswith(f"{naming.CONTENT_TOKENS[content_type]}.mp4")


def test_content_type_literal_matches_the_token_map() -> None:
    assert set(naming.content_types()) == set(ContentType.__args__)  # type: ignore[attr-defined]


#: Plex's Movies-library local-extra suffixes (findings §V4-1.2) — never on a share name.
MOVIE_EXTRA_SUFFIXES = (
    "-trailer",
    "-featurette",
    "-interview",
    "-behindthescenes",
    "-scene",
    "-short",
    "-deleted",
    "-other",
)


def test_share_filename_matches_the_plex_expected_shape() -> None:
    adele = naming.global_filename("Adele", "Chasing Pavements", "music_video")
    ratatat = naming.global_filename("Ratatat", "DESPOT - HOUSE OF BRICKS", "music_video")
    assert adele == "Adele - Chasing Pavements.mp4"
    assert ratatat == "Ratatat - DESPOT - HOUSE OF BRICKS.mp4"
    assert not adele.endswith("-video.mp4")
    assert not ratatat.endswith("-video.mp4")


def test_every_content_type_gets_a_tokenless_share_name_without_a_movie_extra_suffix() -> None:
    for content_type in naming.content_types():
        typed = content_type  # narrowing for mypy: content_types() returns str
        assert isinstance(typed, str)
        share = naming.global_filename("Artist One", "Song One", typed)  # type: ignore[arg-type]
        assert share == "Artist One - Song One.mp4"
        stem = share[: -len(".mp4")]
        for token in naming.SHARE_TOKENS:
            assert not stem.endswith(token)
        for suffix in MOVIE_EXTRA_SUFFIXES:
            assert not stem.endswith(suffix)
        inline = naming.build_filename(
            "inline",
            TRACK,
            "Artist One",
            "Song One",
            typed,  # type: ignore[arg-type]
        )
        assert inline.endswith(f"{naming.CONTENT_TOKENS[content_type]}.mp4")


def test_trailing_share_token_and_strip() -> None:
    for token in naming.CONTENT_TOKENS.values():
        assert naming.trailing_share_token(f"Artist One - Song One{token}") == token
        assert naming.strip_share_token(f"Artist One - Song One{token}") == "Artist One - Song One"
    assert naming.trailing_share_token("Artist One - Song One") is None
    assert naming.strip_share_token("Artist One - Song One") == "Artist One - Song One"
    assert naming.trailing_share_token("Artist One - Song One-Video") is None
    assert naming.strip_share_token("Artist One - Foo -video") == "Artist One - Foo"


def test_episode_filename_uses_the_plex_series_shape() -> None:
    assert naming.SEASON_DIR == "Season 01"
    assert naming.SEASON_NUMBER == 1
    assert naming.show_dirname("AC/DC") == "AC DC"
    assert naming.show_dirname("") == "Unknown"
    assert naming.episode_token(1) == "S01E01"
    assert naming.episode_token(12) == "S01E12"
    assert naming.episode_token(100) == "S01E100"
    assert (
        naming.episode_filename("Adele", "Chasing Pavements", "music_video", 1)
        == "Adele - S01E01 - Chasing Pavements.mp4"
    )
    assert (
        naming.episode_filename("Adele", "Chasing Pavements", "live", 1)
        == "Adele - S01E01 - Chasing Pavements.mp4"
    )


def test_episode_filename_caps_only_the_song_and_falls_back_on_empty_parts() -> None:
    assert (
        naming.episode_filename("AC/DC", 'Back: "in" Black', "music_video", 2)
        == "AC DC - S01E02 - Back in Black.mp4"
    )
    assert naming.episode_filename("", "", "music_video", 1) == (
        "Unknown Artist - S01E01 - Untitled.mp4"
    )
    long_song = "LongSongTitle" * 45
    filename = naming.episode_filename("Artist One", long_song, "music_video", 1)
    stem = filename[: -len(".mp4")]
    assert len(stem) == naming.MAX_FILENAME_CHARS
    assert stem.startswith("Artist One - S01E01 - ")
    for token in naming.SHARE_TOKENS:
        assert not stem.endswith(token)
    for suffix in MOVIE_EXTRA_SUFFIXES:
        assert not stem.endswith(suffix)


def test_episode_token_rejects_non_positive_numbers() -> None:
    for number in (0, -1):
        with pytest.raises(ValueError):
            naming.episode_token(number)
