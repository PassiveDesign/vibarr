"""Pure content-type classifier and the owner-decision-A hold policy (VIBARR-8).

Answers one question about a video upload: **what kind of content is it?**  The answer is
one of thirteen fixed classes — ``official_music_video``, ``official_visualizer``,
``official_lyric``, ``official_audio``, ``live``, ``concert``, ``interview``,
``behind_the_scenes``, ``cover``, ``remix``, ``instrumental``, ``karaoke`` and ``unmarked`` —
plus the matched marker evidence and the source that contributed it.

The module is pure: no I/O, no network, no database.  It imports only the standard library
and two type aliases (``vibarr.models.ContentType`` and ``vibarr.scoring.Decision``); see
``docs/DECISIONS.md`` 54–57 and ``research/findings.md`` §VIBARR-8.

Precedence is deterministic and documented by the table itself:

* the title is scanned first against :data:`TITLE_RULES` — the first matching rule wins.
  Structural classes come before the official labels: interview, behind the scenes, concert
  (``concert`` / ``live at|from|in|on``), live (``live``, ``acoustic``, session/unplugged),
  karaoke, instrumental, cover, remix, then lyric, visualizer, audio, then the official
  video variants (``official [hd|4k|animated|music|remastered] video [remastered]``,
  ``clip officiel``, standalone ``MV``/``M/V``).  A lyric, visualizer, audio or live marker
  therefore beats a bare ``official`` word; ``Official Live Video`` is ``live``; a bare
  ``official`` never qualifies and ``unofficial video`` matches nothing (leading word
  boundary).
* only when the title is ``unmarked`` does the sidecar tier run: ``live_status`` other than
  ``not_live`` → ``live``; then description rules (``Music video by … performing`` → official
  music video; a ``Lyrics:`` heading line → lyric; ``Official Audio`` or ``Listen to … now``
  → audio); then an exact-match tag table; else ``unmarked``.  The title table is never
  re-run against the description (prose would hit ``live``/``cover``).

The hold policy (:func:`apply_policy`) implements owner decision A: only
``official_music_video`` auto-accepts; every other class — ``unmarked`` included — that would
have auto-accepted becomes ``pending`` unless the artist's ``content_types`` explicitly opts
the class in (the five existing naming tokens only).
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal, cast, get_args

from vibarr.models import ContentType
from vibarr.scoring import Decision

ContentClass = Literal[
    "official_music_video",
    "official_visualizer",
    "official_lyric",
    "official_audio",
    "live",
    "concert",
    "interview",
    "behind_the_scenes",
    "cover",
    "remix",
    "instrumental",
    "karaoke",
    "unmarked",
]

#: Every content class, in enum order (the ``naming.content_types()`` idiom).
CLASSES: Final[tuple[str, ...]] = tuple(str(value) for value in get_args(ContentClass))

#: Where the classification came from: the stored/probed title, or a placed-sidecar file.
ContentSource = Literal["title", "probe", "info_json", "description"]

#: Which input field supplied the winning evidence.
EvidenceField = Literal["title", "description", "tags", "live_status"]


@dataclass(frozen=True, slots=True)
class MarkerRule:
    """One title marker rule: class, stable marker label and its compiled pattern."""

    content_class: ContentClass
    marker: str
    pattern: re.Pattern[str]


@dataclass(frozen=True, slots=True)
class DescriptionRule:
    """One description rule (run only when the title is ``unmarked``)."""

    content_class: ContentClass
    marker: str
    pattern: re.Pattern[str]


@dataclass(frozen=True, slots=True)
class TagRule:
    """One tag row: exact lower-cased tag matches, in fixed table order."""

    content_class: ContentClass
    tags: tuple[str, ...]


#: Title marker table — first matching rule in this order wins (the table is the precedence).
#: Precedence consequences pinned by tests: lyric/visualizer/audio/live beat a bare
#: ``official`` word; ``Official Live Video`` → ``live`` (rule 4; rule 3 needs
#: ``live at|from|in|on``); ``Official Visual`` / ``(Visualiser)`` → ``official_visualizer``
#: (rule 14 ``visual\\b`` never matches ``visualizer``; rule 15 catches it); every
#: official-video variant → rule 19; ``clip officiel`` / ``(MV)`` / ``(M/V)`` → rules 20/21;
#: a bare ``official`` never qualifies; ``unofficial video`` matches nothing (leading ``\\b``).
TITLE_RULES: Final[tuple[MarkerRule, ...]] = (
    MarkerRule("interview", "interview", re.compile(r"(?i)\binterview\b")),
    MarkerRule(
        "behind_the_scenes",
        "behind_the_scenes",
        re.compile(r"(?i)\bbehind\s+the\s+scenes\b|\bbts\b|\bmaking\s+of\b"),
    ),
    MarkerRule(
        "concert",
        "concert",
        re.compile(r"(?i)\bconcert\b|\blive\s+(?:at|from|in|on)\b"),
    ),
    MarkerRule("live", "live", re.compile(r"(?i)\blive\b")),
    MarkerRule("live", "live_acoustic", re.compile(r"(?i)\bacoustic\b")),
    MarkerRule("live", "live_session", re.compile(r"(?i)\bsessions?\b|\bunplugged\b")),
    MarkerRule("karaoke", "karaoke", re.compile(r"(?i)\bkaraoke\b")),
    MarkerRule("instrumental", "instrumental", re.compile(r"(?i)\binstrumental\b")),
    MarkerRule("cover", "cover", re.compile(r"(?i)\bcover\b")),
    MarkerRule("remix", "remix", re.compile(r"(?i)\bremix(?:ed|es)?\b")),
    MarkerRule("official_lyric", "lyric_video", re.compile(r"(?i)\bofficial\s+lyric\s+video\b")),
    MarkerRule(
        "official_lyric",
        "lyric_visualiser",
        re.compile(r"(?i)\blyric\s+visuali[sz]er\b"),
    ),
    MarkerRule("official_lyric", "lyric", re.compile(r"(?i)\blyrics?\b")),
    MarkerRule("official_visualizer", "official_visual", re.compile(r"(?i)\bofficial\s+visual\b")),
    MarkerRule("official_visualizer", "visualiser", re.compile(r"(?i)\bvisuali[sz]ers?\b")),
    MarkerRule("official_audio", "official_audio", re.compile(r"(?i)\bofficial\s+audio\b")),
    MarkerRule("official_audio", "audio_bracketed", re.compile(r"(?i)[\(\[]\s*audio\s*[\)\]]")),
    MarkerRule("official_audio", "audio_only", re.compile(r"(?i)\baudio\s+only\b")),
    MarkerRule(
        "official_music_video",
        "official_video",
        re.compile(
            r"(?i)\bofficial\s+(?:(?:hd|4k|animated|music|remastered)\s+)*"
            r"video(?:\s+remastered)?\b"
        ),
    ),
    MarkerRule("official_music_video", "clip_officiel", re.compile(r"(?i)\bclip\s+officiel\b")),
    MarkerRule("official_music_video", "mv", re.compile(r"(?i)\b(?:mv|m/v)\b")),
)

#: Description rules, table order, run only when the title is ``unmarked``.
DESCRIPTION_RULES: Final[tuple[DescriptionRule, ...]] = (
    DescriptionRule(
        "official_music_video",
        "description_music_video_by",
        re.compile(r"(?im)^\s*music\s+video\s+by\s+.+\s+performing\b"),
    ),
    DescriptionRule(
        "official_lyric",
        "description_lyrics_block",
        re.compile(r"(?im)^\s*lyrics?\s*:?\s*$"),
    ),
    DescriptionRule(
        "official_audio",
        "description_official_audio",
        re.compile(r"(?i)\bofficial\s+audio\b"),
    ),
    DescriptionRule(
        "official_audio",
        "description_listen_to",
        re.compile(r"(?im)^\s*listen\s+to\s+.+\s+now\b"),
    ),
)

#: Exact lower-cased tag rows, table order — first row present in the tag set wins.
TAG_RULES: Final[tuple[TagRule, ...]] = (
    TagRule("official_lyric", ("official lyric video", "lyric video", "lyrics")),
    TagRule(
        "official_visualizer",
        ("official visualizer", "official visualiser", "visualizer", "visualiser"),
    ),
    TagRule("official_audio", ("official audio", "audio")),
    TagRule("official_music_video", ("official music video", "official video", "music video")),
)

#: Content classes that have a per-artist opt-in key — exactly the five non-``music_video``
#: naming tokens of ``naming.CONTENT_TOKENS``.  Every other class has no switch.
OPT_IN_KEY: Final[dict[ContentClass, str]] = {
    "official_lyric": "lyrics",
    "live": "live",
    "concert": "concert",
    "interview": "interview",
    "behind_the_scenes": "behind_the_scenes",
}

#: Opted-in class → the naming ``content_type`` written on the video row.
NAMING_CONTENT_TYPE: Final[dict[ContentClass, ContentType]] = {
    "official_lyric": "lyrics",
    "live": "live",
    "concert": "concert",
    "interview": "interview",
    "behind_the_scenes": "behind_the_scenes",
}


@dataclass(frozen=True, slots=True)
class Classification:
    """One classification: the class, the matched marker evidence and the source."""

    content_class: ContentClass
    marker: str | None
    match: str | None
    field: EvidenceField | None
    source: ContentSource

    def evidence_json(self) -> str:
        """The stored evidence JSON (``{marker, match, field}``, sorted keys)."""
        return json.dumps(
            {"marker": self.marker, "match": self.match, "field": self.field},
            ensure_ascii=False,
            sort_keys=True,
        )


@dataclass(frozen=True, slots=True)
class PolicyOutcome:
    """What owner decision A says to do with a screened candidate."""

    decision: Decision
    content_type: ContentType
    held: bool


def classify(
    title: str,
    description: str | None = None,
    tags: Sequence[str] = (),
    live_status: str | None = None,
    *,
    source: ContentSource = "title",
) -> Classification:
    """Classify one upload from its title and, post-download, its sidecar fields."""
    for rule in TITLE_RULES:
        hit = rule.pattern.search(title)
        if hit is not None:
            return Classification(
                content_class=rule.content_class,
                marker=rule.marker,
                match=hit.group(0).strip()[:80],
                field="title",
                source=source,
            )

    # B1 — machine-set live status (any value other than not_live / empty means live).
    if live_status is not None and live_status.strip() not in {"", "not_live"}:
        return Classification(
            content_class="live",
            marker="live_status",
            match=live_status.strip()[:80],
            field="live_status",
            source=source,
        )

    # B2 — description rules (never the raw title table: prose would hit live/cover).
    if description:
        for description_rule in DESCRIPTION_RULES:
            hit = description_rule.pattern.search(description)
            if hit is not None:
                return Classification(
                    content_class=description_rule.content_class,
                    marker=description_rule.marker,
                    match=hit.group(0).strip()[:80],
                    field="description",
                    source=source,
                )

    # B3 — exact lower-cased tag rows.
    lowered = {tag.strip().lower() for tag in tags if tag.strip()}
    if lowered:
        for tag_rule in TAG_RULES:
            for tag in tag_rule.tags:
                if tag in lowered:
                    return Classification(
                        content_class=tag_rule.content_class,
                        marker="tag",
                        match=tag[:80],
                        field="tags",
                        source=source,
                    )

    # B4 — nothing matched.
    return Classification(
        content_class="unmarked",
        marker=None,
        match=None,
        field=None,
        source=source,
    )


def class_enabled(content_types_json: str | None, content_class: ContentClass) -> bool:
    """True only when the artist's ``content_types`` explicitly opts ``content_class`` in.

    Deliberately stricter than ``download._content_type_enabled`` (an absent key counts as
    enabled there): the hold policy must default to *held* for anything the artist did not
    explicitly turn on.  Classes without an opt-in key are always ``False``.
    """
    key = OPT_IN_KEY.get(content_class)
    if key is None:
        return False
    if not isinstance(content_types_json, str) or not content_types_json:
        return False
    try:
        decoded = json.loads(content_types_json)
    except ValueError:
        return False
    if not isinstance(decoded, dict):
        return False
    return cast("dict[str, object]", decoded).get(key) is True


def naming_content_type(content_class: ContentClass) -> ContentType:
    """The naming ``content_type`` for an opted-in class (``music_video`` otherwise)."""
    return NAMING_CONTENT_TYPE.get(content_class, "music_video")


def apply_policy(
    *,
    band: Decision,
    content_class: ContentClass,
    content_types_json: str | None,
    current_content_type: ContentType = "music_video",
) -> PolicyOutcome:
    """Owner decision A: only ``official_music_video`` auto-accepts.

    ``rejected`` stays rejected; ``pending`` stays pending; ``official_music_video`` keeps
    its band; an opt-in-enabled class keeps its band and takes the matching naming
    ``content_type``; any other class (``unmarked`` included) in the ``auto`` band is held
    ``pending``.
    """
    if band == "rejected":
        return PolicyOutcome("rejected", current_content_type, False)
    if content_class == "official_music_video":
        return PolicyOutcome(band, current_content_type, False)
    if class_enabled(content_types_json, content_class):
        return PolicyOutcome(band, naming_content_type(content_class), False)
    if band == "auto":
        return PolicyOutcome("pending", current_content_type, True)
    return PolicyOutcome(band, current_content_type, False)
