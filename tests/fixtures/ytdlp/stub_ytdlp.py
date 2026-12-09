#!/usr/bin/env python3
"""Hand-written ``yt-dlp`` stand-in for the M3 unit tests (plan §M3.6, §0.8).

It is not a mock library: it is a small executable with the real command-line surface the
download engine uses, so the tests exercise the *actual* subprocess path — argv, staging
layout, archive handling and failure output — without ever touching the network.

Supported behaviour
-------------------
``--version``                     prints the pinned version string.
``--output <dir>/<id>.%(ext)s``   creates ``<id>.mp4`` (plus ``.info.json``, ``.description``
                                  and ``.jpg``) in ``<dir>``; the MP4 is a real box structure
                                  whose ``moov`` placement is controlled per video.
``--download-archive <file>``     prints the archive-skip line and exits 0 when the id is
                                  already listed, exactly like yt-dlp.

Per-video behaviour comes from the JSON file named by ``STUB_YTDLP_CONTROL`` (tests write it):
``{"<video_id>": "slowstart" | "nomedia" | "<failure class>"}``.  Failure classes come from
``error_patterns.json`` next to this file, so the samples the classifier is tested against are
the samples this stub emits.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

VERSION = "2026.12.06"
HERE = Path(__file__).resolve().parent


def box(kind: str, payload: bytes = b"") -> bytes:
    """One MP4 box: 4-byte big-endian size, 4-byte type, payload."""
    return (8 + len(payload)).to_bytes(4, "big") + kind.encode("ascii") + payload


def mp4_bytes(*, faststart: bool) -> bytes:
    """A minimal but structurally real MP4 (ftyp + moov + mdat, order chosen)."""
    ftyp = box("ftyp", b"isom\x00\x00\x02\x00isomiso2avc1mp41")
    moov = box("moov", b"\x00" * 16)
    mdat = box("mdat", b"\x00" * 64)
    return ftyp + (moov + mdat if faststart else mdat + moov)


def value_after(argv: list[str], flag: str) -> str | None:
    for index, item in enumerate(argv):
        if item == flag and index + 1 < len(argv):
            return argv[index + 1]
    return None


def control() -> dict[str, str]:
    raw = os.environ.get("STUB_YTDLP_CONTROL")
    if not raw:
        return {}
    try:
        decoded = json.loads(Path(raw).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(decoded, dict):
        return {}
    return {str(key): str(value) for key, value in decoded.items()}


def failure_text(error_class: str) -> str:
    patterns_file = Path(os.environ.get("STUB_YTDLP_PATTERNS", HERE / "error_patterns.json"))
    try:
        patterns = json.loads(patterns_file.read_text(encoding="utf-8"))
        return str(patterns[error_class][0])
    except (OSError, ValueError, KeyError, IndexError):
        return f"ERROR: scripted failure {error_class}"


def record_archive(archive: str | None, video_id: str) -> None:
    """Append the id to the download archive exactly like yt-dlp does after a download."""
    if archive is None:
        return
    path = Path(archive)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"youtube {video_id}\n")


def archive_hit(archive: str | None, video_id: str) -> bool:
    if archive is None:
        return False
    try:
        for line in Path(archive).read_text(encoding="utf-8").splitlines():
            if line.strip().endswith(video_id):
                return True
    except OSError:
        return False
    return False


def main(argv: list[str]) -> int:
    if "--version" in argv:
        print(VERSION)
        return 0
    output = value_after(argv, "--output")
    if output is None:
        print("ERROR: stub requires --output", file=sys.stderr)
        return 2
    video_id = Path(output).name.split(".")[0]
    staging = Path(output).parent
    mode = control().get(video_id, "ok")
    if mode in {
        "bot_check",
        "age_gated",
        "members_only",
        "geo_blocked",
        "removed",
        "no_stream",
        "unknown",
    }:
        print(failure_text(mode), file=sys.stderr)
        return 1
    if archive_hit(value_after(argv, "--download-archive"), video_id):
        print(f"[download] {video_id} has already been recorded in the archive")
        return 0
    staging.mkdir(parents=True, exist_ok=True)
    if mode == "nomedia":
        return 0
    (staging / f"{video_id}.mp4").write_bytes(mp4_bytes(faststart=mode != "slowstart"))
    (staging / f"{video_id}.info.json").write_text(
        json.dumps(
            {
                "id": video_id,
                "title": "Fixture Upload Title",
                "height": 1080,
                "width": 1920,
                "upload_date": "20260102",
                "duration": 214,
                "ext": "mp4",
                "vcodec": "avc1.640028",
                "acodec": "mp4a.40.2",
            }
        ),
        encoding="utf-8",
    )
    (staging / f"{video_id}.description").write_text(
        "Official video.\nDirected by Fixture Director\nhttps://example.test/promo #fixture\n",
        encoding="utf-8",
    )
    (staging / f"{video_id}.jpg").write_bytes(
        b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
    )
    record_archive(value_after(argv, "--download-archive"), video_id)
    print("[download] 100% of 1MiB in 00:00:01 at 1MiB/s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
