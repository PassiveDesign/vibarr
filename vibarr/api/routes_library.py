"""Read-only library API: artists with known/obtained counts and their known music videos."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from vibarr import library
from vibarr.api.deps import get_db, require_api_key

router = APIRouter(prefix="/api", dependencies=[Depends(require_api_key)])


@router.get("/library/artists")
def list_library_artists(
    request: Request, q: str | None = Query(default=None)
) -> dict[str, object]:
    """Every artist with its known/obtained counts (``q`` filters the name, case-insensitive)."""
    artists = library.library_artists(get_db(request), q=q)
    return {"total": len(artists), "artists": artists}


@router.get("/library/artists/{artist_id}")
def library_artist(request: Request, artist_id: int) -> dict[str, object]:
    """One artist with its counts and its known videos (rejected candidates are hidden)."""
    conn = get_db(request)
    artist = library.artist_entry(conn, artist_id)
    if artist is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="artist not found")
    counts = library.artist_library_counts(conn, artist_id)
    videos = [library.library_video_payload(row) for row in library.library_videos(conn, artist_id)]
    return {"artist": artist, "counts": counts.as_dict(), "videos": videos}
