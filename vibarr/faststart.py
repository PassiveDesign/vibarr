"""Top-level MP4 box order — the faststart check (plan §0.6 step 2).

A file is "faststart" when the ``moov`` atom precedes ``mdat``: Plex (and every progressive
player) can then read the index before streaming media.  yt-dlp/ffmpeg only produce that
order when an ffmpeg pass runs with ``-movflags +faststart`` — which the merge path does via
``--postprocessor-args`` and the single-format path does not, so every download gets this
check and, when needed, a lossless remux post-step.

The parser walks the *top-level* boxes only (no nested atom knowledge needed) and is pure
Python — it never shells out, so it is safe to call from the download path and from tests.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

#: Boxes that end the walk early when the file is a partial download.
_EOF_MARKERS = frozenset({"mdat"})


@dataclass(frozen=True, slots=True)
class Box:
    """One top-level box: 4-character type and its byte offset."""

    type: str
    offset: int
    size: int


def top_level_boxes(path: Path, *, limit: int = 64) -> tuple[Box, ...]:
    """The first ``limit`` top-level boxes of ``path``, in file order.

    Raises :class:`ValueError` when the file is too short or the box table is malformed:
    a truncated or non-MP4 file must never be mistaken for a faststart one.
    """
    boxes: list[Box] = []
    with path.open("rb") as handle:
        offset = 0
        while len(boxes) < limit:
            header = handle.read(8)
            if len(header) < 8:
                break
            size = int.from_bytes(header[0:4], "big")
            box_type = header[4:8].decode("latin-1")
            if size == 1:  # 64-bit largesize follows the type
                extended = handle.read(8)
                if len(extended) < 8:
                    raise ValueError(f"{path}: truncated 64-bit box header at {offset}")
                size = int.from_bytes(extended, "big")
            elif size == 0:  # box extends to end of file
                size = path.stat().st_size - offset
            if size < 8:
                raise ValueError(f"{path}: invalid box size {size} at offset {offset}")
            boxes.append(Box(type=box_type, offset=offset, size=size))
            if box_type in _EOF_MARKERS:
                # mdats are usually last and huge; nothing after them changes the verdict.
                break
            offset += size
            if offset >= path.stat().st_size:
                break
            handle.seek(offset)
    if not boxes:
        raise ValueError(f"{path}: no MP4 boxes found")
    return tuple(boxes)


def moov_before_mdat(boxes: tuple[Box, ...]) -> bool:
    """True when ``moov`` appears before ``mdat`` (and both are present)."""
    order = [box.type for box in boxes]
    if "moov" not in order or "mdat" not in order:
        return False
    return order.index("moov") < order.index("mdat")


def check(path: Path) -> tuple[bool, tuple[str, ...]]:
    """``(faststart, box type order)`` for ``path``."""
    boxes = top_level_boxes(path)
    return moov_before_mdat(boxes), tuple(box.type for box in boxes)
