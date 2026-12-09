"""String normalisation shared by artist-name matching and (from M2) track matching.

``norm()`` is the plan §0.5 definition.  M1 only needs it for the Plex name fallback and
the channel-search identity check; M2 extends this module with the track-matching gates.
"""

from __future__ import annotations

import re
import unicodedata

#: ``(...)`` / ``[...]`` groups that carry edition noise, not title identity.
_NOISE_GROUP = re.compile(
    r"[\(\[][^)\]]*(?i:feat|featuring|remaster|edition|deluxe|live|single|version|mix)[^)\]]*[\)\]]"
)
_FEAT_CUT = re.compile(r"(?i)\s(feat|ft|featuring)\.?\s.*$")
_PUNCTUATION = re.compile(r"[^a-z0-9]+")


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
