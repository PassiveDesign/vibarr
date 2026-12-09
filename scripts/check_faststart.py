#!/usr/bin/env python3
"""``scripts/check_faststart.py <file.mp4>`` — print the top-level MP4 box order.

Exit code 0 when ``moov`` precedes ``mdat`` (faststart), 1 when it does not, 2 when the file
is not a readable MP4.  The parser itself lives in :mod:`vibarr.faststart` so the download
engine and the Docker image use the very same code path as this operator-facing script.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vibarr.faststart import check  # noqa: E402 - path bootstrap must run first


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: check_faststart.py <file.mp4>", file=sys.stderr)
        return 2
    path = Path(argv[1])
    try:
        faststart, order = check(path)
    except (OSError, ValueError) as exc:
        print(f"not an MP4 I can read: {exc}", file=sys.stderr)
        return 2
    print(f"boxes: {', '.join(order)}")
    print(f"moov-first: {'yes' if faststart else 'no'}")
    return 0 if faststart else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
