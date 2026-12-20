"""Pure content classifier and hold policy: marker table, precedence, sidecar tier, opt-in.

Every title here is invented (`Band Two`, `Song Title`, `Fixture Artist`) — no real artist
or upload is quoted.
"""

from __future__ import annotations

import json

from vibarr import content

PLAIN = "Band Two - Song Title"
DEFAULT_CONTENT_TYPES = (
    '{"music_video":true,"live":false,"lyrics":false,"concert":false,'
    '"interview":false,"behind_the_scenes":false}'
)


def test_marker_table_classifies_every_required_variant() -> None:
    table = (
        (f"{PLAIN} (Official Music Video)", "official_music_video", "official_video"),
        (f"{PLAIN} (Official Video)", "official_music_video", "official_video"),
        (f"{PLAIN} (Official 4K Video)", "official_music_video", "official_video"),
        (
            f"{PLAIN} (Official HD Remastered Video)",
            "official_music_video",
            "official_video",
        ),
        (f"{PLAIN} Official Video Remastered", "official_music_video", "official_video"),
        (f"{PLAIN} (Official Animated Video)", "official_music_video", "official_video"),
        (f"{PLAIN} Official HD Music Video", "official_music_video", "official_video"),
        (f"{PLAIN} (Clip Officiel)", "official_music_video", "clip_officiel"),
        (f"{PLAIN} (MV)", "official_music_video", "mv"),
        (f"{PLAIN} (M/V)", "official_music_video", "mv"),
        (f"{PLAIN} (Official Visualiser)", "official_visualizer", "visualiser"),
        (f"{PLAIN} (Official Visual)", "official_visualizer", "official_visual"),
        (f"{PLAIN} (Visualizer Video)", "official_visualizer", "visualiser"),
        (f"{PLAIN} (Official Lyric Video)", "official_lyric", "lyric_video"),
        (f"{PLAIN} Lyric Video", "official_lyric", "lyric"),
        (f"{PLAIN} (Lyrics)", "official_lyric", "lyric"),
        (f"{PLAIN} Official Audio", "official_audio", "official_audio"),
        (f"{PLAIN} (Audio)", "official_audio", "audio_bracketed"),
        (f"{PLAIN} Audio Only", "official_audio", "audio_only"),
        (f"{PLAIN} (Official Live Video)", "live", "live"),
        (f"{PLAIN} Live at Wembley Arena", "concert", "concert"),
        (f"{PLAIN} Live from Somewhere", "concert", "concert"),
        (f"{PLAIN} Live in Tokyo", "concert", "concert"),
        (f"{PLAIN} (Acoustic)", "live", "live_acoustic"),
        (f"{PLAIN} (Unplugged)", "live", "live_session"),
        (f"{PLAIN} (Studio Session)", "live", "live_session"),
        (f"{PLAIN} (Cover)", "cover", "cover"),
        (f"{PLAIN} Remix", "remix", "remix"),
        (f"{PLAIN} (Instrumental)", "instrumental", "instrumental"),
        (f"{PLAIN} (Karaoke)", "karaoke", "karaoke"),
        (f"{PLAIN} Interview", "interview", "interview"),
        (f"{PLAIN} (Behind the Scenes)", "behind_the_scenes", "behind_the_scenes"),
        (f"{PLAIN} (BTS)", "behind_the_scenes", "behind_the_scenes"),
        (f"{PLAIN} Making Of", "behind_the_scenes", "behind_the_scenes"),
    )
    for title, expected_class, expected_marker in table:
        result = content.classify(title)
        assert result.content_class == expected_class, title
        assert result.marker == expected_marker, title
        assert result.field == "title", title
        assert result.source == "title", title
        assert result.match, title
        assert result.match in title, title
        assert 0 < len(result.match) <= 80, title


def test_precedence_lyric_visualizer_audio_and_live_beat_a_bare_official_word() -> None:
    cases = (
        (f"{PLAIN} (Official Live Video)", "live"),
        (f"{PLAIN} (Official Visual)", "official_visualizer"),
        (f"{PLAIN} (Official Lyric Video)", "official_lyric"),
        (f"{PLAIN} Official Audio", "official_audio"),
        (f"{PLAIN} (Official Video)", "official_music_video"),
        (f"{PLAIN} (Official)", "unmarked"),
        ("unofficial video", "unmarked"),
    )
    for title, expected in cases:
        assert content.classify(title).content_class == expected, title


def test_acoustic_live_at_and_session_markers_map_to_non_auto_classes() -> None:
    acoustic = content.classify(f"{PLAIN} (Acoustic)")
    assert (acoustic.content_class, acoustic.marker) == ("live", "live_acoustic")
    for phrase in ("Live at Wembley Arena", "Live from Somewhere", "Live in Tokyo"):
        concert = content.classify(f"{PLAIN} {phrase}")
        assert (concert.content_class, concert.marker) == ("concert", "concert")
    for phrase in ("(Studio Session)", "(Unplugged)"):
        session = content.classify(f"{PLAIN} {phrase}")
        assert (session.content_class, session.marker) == ("live", "live_session")
    for title in (
        f"{PLAIN} (Acoustic)",
        f"{PLAIN} Live at Wembley Arena",
        f"{PLAIN} (Studio Session)",
    ):
        assert content.classify(title).content_class != "official_music_video"


def test_unmarked_when_nothing_matches() -> None:
    plain = content.classify(PLAIN)
    assert plain.content_class == "unmarked"
    assert plain.marker is None
    assert plain.match is None
    assert plain.field is None
    assert content.classify("").content_class == "unmarked"


def test_description_rules_classify_a_plain_title() -> None:
    vevo = content.classify(
        PLAIN,
        description="Music video by Fixture Artist performing Fixture Song\nMore text.",
    )
    assert (vevo.content_class, vevo.field) == ("official_music_video", "description")

    lyrics = content.classify(PLAIN, description="Songs.\n\nLyrics:\nline one")
    assert (lyrics.content_class, lyrics.field) == ("official_lyric", "description")

    official_audio = content.classify(PLAIN, description="Official Audio")
    assert (official_audio.content_class, official_audio.field) == ("official_audio", "description")

    listen = content.classify(
        PLAIN, description="Listen to 'Fixture Song' now: https://example.test/x"
    )
    assert (listen.content_class, listen.field) == ("official_audio", "description")

    live = content.classify(PLAIN, live_status="was_live")
    assert (live.content_class, live.field) == ("live", "live_status")

    assert content.classify(PLAIN, live_status="not_live").content_class == "unmarked"

    tagged = content.classify(PLAIN, tags=("official lyric video",))
    assert (tagged.content_class, tagged.field) == ("official_lyric", "tags")

    tagged_case = content.classify(PLAIN, tags=("Official Audio",))
    assert (tagged_case.content_class, tagged_case.field) == ("official_audio", "tags")

    assert content.classify(PLAIN, tags=("live",)).content_class == "unmarked"


def test_title_markers_win_over_sidecar_evidence() -> None:
    result = content.classify(
        f"{PLAIN} (Official Video)",
        description="Lyrics:\nline one",
        live_status="was_live",
    )
    assert result.content_class == "official_music_video"
    assert result.field == "title"
    assert result.source == "title"


def test_class_opt_in_and_naming_tables_cover_the_five_naming_tokens() -> None:
    assert set(content.OPT_IN_KEY) == {
        "official_lyric",
        "live",
        "concert",
        "interview",
        "behind_the_scenes",
    }
    assert content.naming_content_type("official_lyric") == "lyrics"
    assert content.naming_content_type("live") == "live"
    assert content.naming_content_type("concert") == "concert"
    assert content.naming_content_type("interview") == "interview"
    assert content.naming_content_type("behind_the_scenes") == "behind_the_scenes"
    for cls in (
        "official_music_video",
        "official_visualizer",
        "official_audio",
        "cover",
        "remix",
        "instrumental",
        "karaoke",
        "unmarked",
    ):
        assert content.naming_content_type(cls) == "music_video"  # type: ignore[arg-type]

    for cls in ("official_lyric", "live", "concert", "interview", "behind_the_scenes"):
        assert content.class_enabled(DEFAULT_CONTENT_TYPES, cls) is False  # type: ignore[arg-type]
    assert content.class_enabled('{"lyrics": true}', "official_lyric") is True
    assert content.class_enabled('{"lyrics": "true"}', "official_lyric") is False
    assert content.class_enabled("{}", "official_lyric") is False
    assert content.class_enabled("not json", "official_lyric") is False
    assert content.class_enabled(None, "official_lyric") is False
    assert content.class_enabled('{"lyrics": true}', "official_audio") is False
    assert content.class_enabled('{"lyrics": true}', "unmarked") is False


def test_policy_holds_every_non_official_class_that_would_auto_accept() -> None:
    for cls in content.CLASSES:
        outcome = content.apply_policy(
            band="auto",
            content_class=cls,  # type: ignore[arg-type]
            content_types_json=DEFAULT_CONTENT_TYPES,
        )
        if cls == "official_music_video":
            assert outcome.decision == "auto"
            assert outcome.held is False
            assert outcome.content_type == "music_video"
        else:
            assert outcome.decision == "pending", cls
            assert outcome.held is True, cls
            assert outcome.content_type == "music_video", cls


def test_policy_leaves_pending_rejected_and_opt_in_cases_alone() -> None:
    for cls in content.CLASSES:
        pending = content.apply_policy(
            band="pending",
            content_class=cls,  # type: ignore[arg-type]
            content_types_json=DEFAULT_CONTENT_TYPES,
        )
        assert pending.decision == "pending"
        assert pending.held is False
        rejected = content.apply_policy(
            band="rejected",
            content_class=cls,  # type: ignore[arg-type]
            content_types_json=DEFAULT_CONTENT_TYPES,
        )
        assert rejected.decision == "rejected"
        assert rejected.held is False

    opted_in = content.apply_policy(
        band="auto",
        content_class="official_lyric",
        content_types_json='{"lyrics": true}',
    )
    assert (opted_in.decision, opted_in.content_type, opted_in.held) == ("auto", "lyrics", False)
    pending_opt_in = content.apply_policy(
        band="pending",
        content_class="official_lyric",
        content_types_json='{"lyrics": true}',
    )
    assert pending_opt_in.decision == "pending"
    assert pending_opt_in.content_type == "lyrics"
    disabled = content.apply_policy(
        band="auto",
        content_class="official_lyric",
        content_types_json='{"lyrics": false}',
    )
    assert (disabled.decision, disabled.held) == ("pending", True)
    unmarked = content.apply_policy(
        band="auto",
        content_class="unmarked",
        content_types_json='{"lyrics": true}',
    )
    assert (unmarked.decision, unmarked.held) == ("pending", True)


def test_evidence_json_round_trips_the_marker_match_and_field() -> None:
    classified = content.classify(f"{PLAIN} (Official Lyric Video)")
    decoded = json.loads(classified.evidence_json())
    assert decoded == {"marker": "lyric_video", "match": "Official Lyric Video", "field": "title"}
    assert list(decoded) == ["field", "marker", "match"]
    unmarked = content.classify(PLAIN)
    assert json.loads(unmarked.evidence_json()) == {"marker": None, "match": None, "field": None}
