"""Server-rendered UI routes (Jinja2, no build step).

Pages and form handlers live here; they reuse the same query helpers and channel functions
as the JSON API.  ``VIBARR_UI_PASSWORD`` turns on HTTP Basic (user ``vibarr``); an empty
password leaves the LAN-only UI open, as documented in plan §0.4.
"""

from __future__ import annotations

import secrets
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates

from vibarr import channels, worker
from vibarr.api.deps import get_db, get_settings
from vibarr.api.routes_artists import _artist_row, artist_summaries
from vibarr.channels import UC_RE, parse_youtube_target
from vibarr.models import ChannelRole

router = APIRouter(prefix="/ui")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
_basic = HTTPBasic(auto_error=False)
_ROLES: dict[str, ChannelRole] = {
    "official": "official",
    "vevo": "vevo",
    "topic": "topic",
    "label": "label",
    "inferred": "inferred",
}


def require_ui_auth(
    request: Request,
    credentials: Annotated[HTTPBasicCredentials | None, Depends(_basic)],
) -> None:
    """HTTP Basic when ``VIBARR_UI_PASSWORD`` is set; open otherwise."""
    settings = get_settings(request)
    if not settings.ui_password:
        return
    if (
        credentials is not None
        and secrets.compare_digest(credentials.username, "vibarr")
        and secrets.compare_digest(credentials.password, settings.ui_password)
    ):
        return
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="authentication required",
        headers={"WWW-Authenticate": "Basic"},
    )


@router.get("/artists", response_class=HTMLResponse, dependencies=[Depends(require_ui_auth)])
def artists_page(request: Request) -> HTMLResponse:
    """The artist grid with per-artist channels and the override form."""
    conn = get_db(request)
    summaries = artist_summaries(conn)
    return templates.TemplateResponse(
        request=request,
        name="artists.html",
        context={"artists": summaries, "total": len(summaries)},
    )


@router.post("/artists/{artist_id}/channels", dependencies=[Depends(require_ui_auth)])
async def add_channel_form(request: Request, artist_id: int) -> RedirectResponse:
    """Handle the override/verify form (urlencoded; no multipart dependency needed)."""
    form = await request.form()
    channel = str(form.get("channel") or "").strip()
    role = str(form.get("role") or "official")
    conn = get_db(request)
    _artist_row(conn, artist_id)
    resolved = _resolve_form_channel(request, channel)
    role_value = _ROLES.get(role, "official")
    channels.add_channel(
        conn,
        artist_id=artist_id,
        channel_id=resolved,
        role=role_value,
        source="override",
        verified=True,
        approved_by="user",
        url=channels.canonical_channel_url(resolved),
    )
    return RedirectResponse(url="/ui/artists", status_code=status.HTTP_303_SEE_OTHER)


@router.post(
    "/artists/{artist_id}/channels/{channel_id}/approve",
    dependencies=[Depends(require_ui_auth)],
)
def approve_channel_form(request: Request, artist_id: int, channel_id: str) -> RedirectResponse:
    """Approve a seeded channel (the action an ``inferred`` row needs)."""
    conn = get_db(request)
    _artist_row(conn, artist_id)
    channels.approve_channel(conn, artist_id, channel_id)
    return RedirectResponse(url="/ui/artists", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/artists/{artist_id}/sync", dependencies=[Depends(require_ui_auth)])
def sync_artist_form(request: Request, artist_id: int) -> RedirectResponse:
    """Queue a track refresh from the artist grid."""
    conn = get_db(request)
    _artist_row(conn, artist_id)
    worker.enqueue(conn, "sync_tracks", {"artist_id": artist_id})
    return RedirectResponse(url="/ui/artists", status_code=status.HTTP_303_SEE_OTHER)


def _resolve_form_channel(request: Request, raw: str) -> str:
    value = raw.strip()
    if UC_RE.match(value):
        return value
    target = parse_youtube_target(value)
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="not a YouTube channel URL"
        )
    if target.channel_id is not None:
        return target.channel_id
    if target.probe_url is not None:
        resolved = channels.build_probe(get_settings(request)).resolve(target.probe_url).channel_id
        if resolved is not None:
            return resolved
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail="could not resolve a canonical channel id",
    )
