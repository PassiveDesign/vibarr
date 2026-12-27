"""Server-rendered UI routes (Jinja2, no build step).

Pages and form handlers live here; they reuse the same query helpers and channel functions
as the JSON API.  ``VIBARR_UI_PASSWORD`` turns on HTTP Basic (user ``vibarr``); an empty
password leaves the LAN-only UI open, as documented in plan §0.4.
"""

from __future__ import annotations

import logging
import re
import secrets
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates

from vibarr import __version__, channels, content, download, library, plex_refresh, worker
from vibarr.api import routes_queue, routes_videos
from vibarr.api.deps import get_db, get_settings, get_store
from vibarr.api.routes_artists import _artist_row, artist_summaries
from vibarr.channels import UC_RE, parse_youtube_target
from vibarr.config import RUNTIME_FIELDS, Settings
from vibarr.models import ChannelRole
from vibarr.runtime_settings import ADVANCED_GROUP, SPECS, Change, SettingsStore, to_text

logger = logging.getLogger("vibarr.ui")
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _same_authority(source: str, host: str) -> bool:
    """True when the ``Origin``/``Referer`` URL names the same host and port as ``host``.

    The scheme is not compared: a TLS-terminating proxy makes it ``https`` in the browser and
    ``http`` here.  It only supplies the default port.
    """
    try:
        origin = urlsplit(source.strip())
        target = urlsplit(f"//{host.strip()}")
        origin_port, target_port = origin.port, target.port
    except ValueError:
        return False
    if origin.scheme not in {"http", "https"} or not origin.hostname:
        return False
    default = 443 if origin.scheme == "https" else 80
    return origin.hostname == target.hostname and (origin_port or default) == (
        target_port or default
    )


def require_same_origin(request: Request) -> None:
    """Refuse a state-changing UI request that did not come from Vibarr's own pages.

    ``Origin`` decides when present (``null`` never matches), else ``Referer``; with neither
    the request is refused.  ``X-Forwarded-Host`` is accepted beside ``Host`` for reverse
    proxies: a cross-site HTML form cannot set it.
    """
    if request.method in _SAFE_METHODS:
        return
    source = request.headers.get("origin") or request.headers.get("referer") or ""
    forwarded = request.headers.get("x-forwarded-host", "").split(",")[0]
    hosts = [host for host in (request.headers.get("host", ""), forwarded) if host.strip()]
    if any(_same_authority(source, host) for host in hosts):
        return
    logger.warning(
        "refused a cross-origin UI request",
        extra={"event": "ui_origin_refused", "path": request.url.path, "hosts": hosts},
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN, detail="cross-origin request refused"
    )


router = APIRouter(prefix="/ui", dependencies=[Depends(require_same_origin)])
redirect_router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals["app_version"] = __version__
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


async def form_fields(request: Request) -> dict[str, str]:
    """The urlencoded form body, first value per field, without ``python-multipart``.

    A dependency, so the handlers stay plain ``def`` and run in the threadpool: a yt-dlp probe,
    a file move or a busy database must not stall the event loop.
    """
    body = (await request.body()).decode("utf-8", "replace")
    values = parse_qs(body, keep_blank_values=True)
    return {key: items[0].strip() for key, items in values.items()}


FormFields = Annotated[dict[str, str], Depends(form_fields)]

REVIEW_PAGE_SIZE = 200
VIDEOS_PAGE_SIZE = 500
_REVIEW_KEYS = ("class", "artist_id", "page")
_VIDEOS_KEYS = ("artist_id", "video_id", "album", "track_id", "page")
_VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")


async def selected_ids(request: Request) -> tuple[str, ...]:
    """Every ticked ``video_id``, without repeats.  At most one review page of them."""
    body = (await request.body()).decode("utf-8", "replace")
    values = parse_qs(body, keep_blank_values=True).get("video_id", [])
    ids = tuple(dict.fromkeys(values))
    if len(ids) > REVIEW_PAGE_SIZE:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="too many videos selected"
        )
    if not all(_VIDEO_ID_RE.fullmatch(video_id) for video_id in ids):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="malformed video id"
        )
    return ids


SelectedIds = Annotated[tuple[str, ...], Depends(selected_ids)]

PageNumber = Annotated[int, Query(ge=1, le=1_000_000)]


def _id_filter(raw: str, name: str) -> int | None:
    """A numeric filter value; empty (what "All artists" submits) means no filter."""
    value = raw.strip()
    if not value:
        return None
    if not (value.isascii() and value.isdigit() and len(value) <= 18):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"{name} must be a number"
        )
    return int(value)


def _set_params(params: Mapping[str, object]) -> dict[str, str]:
    """The parameters worth keeping in a URL: not empty, and not page 1."""
    return {
        key: str(value)
        for key, value in params.items()
        if value not in (None, "") and not (key == "page" and str(value) == "1")
    }


def _ui_url(path: str, params: Mapping[str, object]) -> str:
    query = urlencode(_set_params(params))
    return f"{path}?{query}" if query else path


def _return_url(form: Mapping[str, str]) -> str:
    """Where a form goes back to: the filtered page it was sent from."""
    if form.get("view") == "videos":
        return _ui_url("/ui/videos", {key: form.get(key, "") for key in _VIDEOS_KEYS})
    return _ui_url("/ui/review", {key: form.get(key, "") for key in _REVIEW_KEYS})


def _fetch_page(
    fetch: Callable[[int], tuple[int, list[sqlite3.Row]]], page: int, size: int
) -> tuple[int, int, int, list[sqlite3.Row]]:
    """``(page, last page, total, rows)``; a page past the end becomes the last page."""
    total, rows = fetch((page - 1) * size)
    last = max(1, (total + size - 1) // size)
    if page > last:
        page = last
        total, rows = fetch((page - 1) * size)
    return page, last, total, rows


def _pager(path: str, params: Mapping[str, object], page: int, last: int) -> dict[str, object]:
    return {
        "page": page,
        "last": last,
        "previous": _ui_url(path, {**params, "page": page - 1}) if page > 1 else None,
        "next": _ui_url(path, {**params, "page": page + 1}) if page < last else None,
    }


def _pending_artists(conn: sqlite3.Connection, selected: int | None) -> list[dict[str, object]]:
    """Artists with pending videos, plus the selected one even when it has none left."""
    rows = conn.execute(
        "SELECT a.id, a.name, COUNT(v.video_id) AS pending FROM artist a "
        "LEFT JOIN video v ON v.artist_id = a.id AND v.status = 'discovered' "
        "AND v.decision IS NULL GROUP BY a.id HAVING COUNT(v.video_id) > 0 OR a.id = ? "
        "ORDER BY a.name COLLATE NOCASE, a.id",
        (selected,),
    ).fetchall()
    return [
        {"id": int(row["id"]), "name": str(row["name"]), "pending": int(row["pending"])}
        for row in rows
    ]


@router.post("/artists/{artist_id}/channels", dependencies=[Depends(require_ui_auth)])
def add_channel_form(request: Request, artist_id: int, form: FormFields) -> RedirectResponse:
    """Handle the override/verify form (urlencoded; no multipart dependency needed)."""
    channel = form.get("channel", "")
    role = form.get("role") or "official"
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


@router.get("/library", response_class=HTMLResponse, dependencies=[Depends(require_ui_auth)])
def library_page(request: Request, q: str = "") -> HTMLResponse:
    """Read-only browse view: every artist with its known/obtained counts."""
    conn = get_db(request)
    artists = library.library_artists(conn, q=q or None)
    return templates.TemplateResponse(
        request=request,
        name="library.html",
        context={
            **base_context(request),
            "artists": artists,
            "total": len(artists),
            "q": q,
            "classes_by_artist": library.class_counts(conn),
        },
    )


@router.get(
    "/library/{artist_id}", response_class=HTMLResponse, dependencies=[Depends(require_ui_auth)]
)
def library_artist_page(request: Request, artist_id: int) -> HTMLResponse:
    """One artist's known music videos, marked obtained or not.  No mutating forms."""
    conn = get_db(request)
    artist = library.artist_entry(conn, artist_id)
    if artist is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="artist not found")
    videos = [library.library_video_payload(row) for row in library.library_videos(conn, artist_id)]
    return templates.TemplateResponse(
        request=request,
        name="library_artist.html",
        context={
            **base_context(request),
            "artist": artist,
            "counts": library.artist_library_counts(conn, artist_id).as_dict(),
            "videos": videos,
            "total": len(videos),
        },
    )


_PROBLEM_VIEWS: tuple[str, ...] = ("failed", "ignored")


def _problems_url(view: str, artist_id: str, error_class: str) -> str:
    """The `/ui/problems` URL for the current view + filters (form redirect target)."""
    params: dict[str, str] = {"view": view if view in _PROBLEM_VIEWS else "failed"}
    if artist_id:
        params["artist_id"] = artist_id
    if error_class:
        params["error_class"] = error_class
    return "/ui/problems?" + urlencode(params)


@router.get("/problems", response_class=HTMLResponse, dependencies=[Depends(require_ui_auth)])
def problems_page(
    request: Request,
    view: str = "failed",
    artist_id: int | None = None,
    error_class: str | None = None,
) -> HTMLResponse:
    """Failed downloads (default) and ignored videos, with per-row Retry/Ignore/Unignore forms."""
    conn = get_db(request)
    selected = view if view in _PROBLEM_VIEWS else "failed"
    total, rows = routes_videos.select_videos(
        conn, status_filter=selected, artist_id=artist_id, error_class=error_class, limit=500
    )
    artists = [
        {"id": int(row["id"]), "name": str(row["name"])}
        for row in conn.execute(
            "SELECT id, name FROM artist ORDER BY name COLLATE NOCASE, id"
        ).fetchall()
    ]
    classes = [
        str(row[0])
        for row in conn.execute(
            "SELECT DISTINCT error_class FROM video WHERE status = 'failed' "
            "AND error_class IS NOT NULL ORDER BY error_class"
        ).fetchall()
    ]
    return templates.TemplateResponse(
        request=request,
        name="problems.html",
        context={
            **base_context(request),
            "view": selected,
            "videos": [routes_videos.video_payload(row) for row in rows],
            "total": total,
            "artists": artists,
            "error_classes": classes,
            "artist_id": artist_id,
            "error_class": error_class or "",
        },
    )


@router.post("/problems/{video_id}/retry", dependencies=[Depends(require_ui_auth)])
def problems_retry_form(request: Request, video_id: str, form: FormFields) -> RedirectResponse:
    """Retry one failed/ignored video from the Problems page."""
    view = form.get("view", "")
    artist_id = form.get("artist_id", "")
    error_class = form.get("error_class", "")
    routes_videos.retry_video(
        get_db(request), video_id, settings=get_settings(request), actor="user"
    )
    return RedirectResponse(
        url=_problems_url(view, artist_id, error_class), status_code=status.HTTP_303_SEE_OTHER
    )


@router.post("/problems/{video_id}/ignore", dependencies=[Depends(require_ui_auth)])
def problems_ignore_form(request: Request, video_id: str, form: FormFields) -> RedirectResponse:
    """Ignore one video from the Problems page."""
    view = form.get("view", "")
    artist_id = form.get("artist_id", "")
    error_class = form.get("error_class", "")
    routes_videos.ignore_video(get_db(request), video_id, actor="user")
    return RedirectResponse(
        url=_problems_url(view, artist_id, error_class), status_code=status.HTTP_303_SEE_OTHER
    )


@router.post("/problems/{video_id}/unignore", dependencies=[Depends(require_ui_auth)])
def problems_unignore_form(request: Request, video_id: str, form: FormFields) -> RedirectResponse:
    """Return one ignored video to the library."""
    view = form.get("view", "")
    artist_id = form.get("artist_id", "")
    error_class = form.get("error_class", "")
    routes_videos.unignore_video(get_db(request), video_id, actor="user")
    return RedirectResponse(
        url=_problems_url(view, artist_id, error_class), status_code=status.HTTP_303_SEE_OTHER
    )


@router.get("/review", response_class=HTMLResponse, dependencies=[Depends(require_ui_auth)])
def review_page(
    request: Request,
    content_class: str | None = Query(default=None, alias="class"),
    artist_id: str = "",
    page: PageNumber = 1,
) -> HTMLResponse:
    """The pending review queue: score breakdown, thumbnail, approve/reject, filters."""
    conn = get_db(request)
    selected = content_class if content_class in content.CLASSES else None
    artist = _id_filter(artist_id, "artist_id")
    number, last, total, rows = _fetch_page(
        lambda offset: routes_videos.select_pending(
            conn,
            class_filter=selected,
            artist_id=artist,
            limit=REVIEW_PAGE_SIZE,
            offset=offset,
        ),
        page,
        REVIEW_PAGE_SIZE,
    )
    filters: dict[str, object] = {"class": selected, "artist_id": artist}
    return templates.TemplateResponse(
        request=request,
        name="review.html",
        context={
            "videos": [routes_videos.video_payload(row) for row in rows],
            "total": total,
            "content_class": selected or "",
            "classes": list(content.CLASSES),
            "artists": _pending_artists(conn, artist),
            "artist_id": artist,
            "auto_accept": get_settings(request).score_auto_accept,
            "approve_all_url": _ui_url("/ui/review/approve-all", filters),
            "reject_all_url": _ui_url("/ui/review/reject-all", {**filters, "page": number}),
            "filtered": bool(_set_params(filters)),
            "pager": _pager("/ui/review", filters, number, last),
            "keep": _set_params({**filters, "page": number}),
        },
    )


def _bulk_filter(raw_class: str, raw_artist: str) -> tuple[str | None, int | None]:
    """The filter to decide on.  A bad value is refused: it must never widen to "everything"."""
    if raw_class and raw_class not in content.CLASSES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="unknown content class"
        )
    return raw_class or None, _id_filter(raw_artist, "artist_id")


def _approval_page(
    request: Request,
    context: Mapping[str, object],
    *,
    count: int,
    skipped: tuple[routes_videos.SkippedVideo, ...],
    token: str | None,
    changed: bool = False,
    status_code: int = 200,
) -> HTMLResponse:
    """The confirmation (``token`` set) or the report (``token`` is ``None``)."""
    reasons = Counter(item.reason for item in skipped)
    return templates.TemplateResponse(
        request=request,
        name="approve_all.html",
        status_code=status_code,
        context={
            "done": token is None,
            "token": token,
            "changed": changed,
            "count": count,
            "matched": count + len(skipped),
            "skipped": [item.as_dict() for item in skipped],
            "reasons": [
                {"count": number, "message": routes_videos.SKIP_MESSAGES[reason]}
                for reason, number in reasons.most_common()
            ],
            "still_pending": any(item.reason != routes_videos.NOT_PENDING for item in skipped),
            "max_per_hour": get_settings(request).max_downloads_per_hour,
            **context,
        },
    )


def _approve_all_page(
    request: Request,
    *,
    class_filter: str | None,
    artist_id: int | None,
    count: int,
    skipped: tuple[routes_videos.SkippedVideo, ...],
    token: str | None = None,
    changed: bool = False,
) -> HTMLResponse:
    """The "Approve all" confirmation or report for one review filter."""
    conn = get_db(request)
    artist = str(_artist_row(conn, artist_id)["name"]) if artist_id is not None else ""
    filters: dict[str, object] = {"class": class_filter, "artist_id": artist_id}
    context: dict[str, object] = {
        "title": "Approve all",
        "action": "/ui/review/approve-all",
        "selection": None,
        "content_class": class_filter or "",
        "artist": artist,
        "keep": _set_params(filters),
        "review_url": _ui_url("/ui/review", filters),
    }
    return _approval_page(
        request,
        context,
        count=count,
        skipped=skipped,
        token=token,
        changed=changed,
    )


@router.get(
    "/review/approve-all", response_class=HTMLResponse, dependencies=[Depends(require_ui_auth)]
)
def approve_all_page(
    request: Request,
    content_class: str = Query(default="", alias="class"),
    artist_id: str = "",
    changed: bool = False,
) -> HTMLResponse:
    """Show how many videos "Approve all" would approve and skip.  Changes nothing."""
    class_filter, artist = _bulk_filter(content_class, artist_id)
    plan = routes_videos.plan_bulk_approval(
        get_settings(request), get_db(request), class_filter=class_filter, artist_id=artist
    )
    return _approve_all_page(
        request,
        class_filter=class_filter,
        artist_id=artist,
        count=len(plan.ready),
        skipped=plan.skipped,
        token=plan.token,
        changed=changed,
    )


@router.post("/review/approve-all", dependencies=[Depends(require_ui_auth)])
def approve_all_form(request: Request, form: FormFields) -> Response:
    """Approve exactly the confirmed videos, or ask again when that set has changed."""
    class_filter, artist = _bulk_filter(form.get("class", ""), form.get("artist_id", ""))
    result = routes_videos.approve_pending(
        get_settings(request),
        get_db(request),
        token=form.get("token", ""),
        class_filter=class_filter,
        artist_id=artist,
        actor="user",
    )
    if result is None:
        again: dict[str, object] = {"class": class_filter, "artist_id": artist, "changed": "true"}
        return RedirectResponse(
            url=_ui_url("/ui/review/approve-all", again), status_code=status.HTTP_303_SEE_OTHER
        )
    return _approve_all_page(
        request,
        class_filter=class_filter,
        artist_id=artist,
        count=result.approved,
        skipped=result.skipped,
    )


def _approve_selected_page(
    request: Request,
    form: Mapping[str, str],
    ids: tuple[str, ...],
    *,
    count: int = 0,
    skipped: tuple[routes_videos.SkippedVideo, ...] = (),
    token: str | None = None,
    changed: bool = False,
    status_code: int = 200,
) -> HTMLResponse:
    keep = _set_params({key: form.get(key, "") for key in _REVIEW_KEYS})
    context: dict[str, object] = {
        "title": "Approve selected",
        "action": "/ui/review/approve-selected/confirm",
        "selection": ids,
        "keep": keep,
        "review_url": _ui_url("/ui/review", keep),
    }
    return _approval_page(
        request,
        context,
        count=count,
        skipped=skipped,
        token=token,
        changed=changed,
        status_code=status_code,
    )


@router.post(
    "/review/approve-selected",
    response_class=HTMLResponse,
    dependencies=[Depends(require_ui_auth)],
)
def approve_selected_page(request: Request, form: FormFields, ids: SelectedIds) -> HTMLResponse:
    """Show how many ticked videos would be approved and skipped.  Changes nothing."""
    if not ids:
        return _approve_selected_page(request, form, ids)
    plan = routes_videos.plan_selected_approval(get_settings(request), get_db(request), ids)
    return _approve_selected_page(
        request, form, ids, count=len(plan.ready), skipped=plan.skipped, token=plan.token
    )


@router.post(
    "/review/approve-selected/confirm",
    response_class=HTMLResponse,
    dependencies=[Depends(require_ui_auth)],
)
def approve_selected_form(request: Request, form: FormFields, ids: SelectedIds) -> HTMLResponse:
    """Approve exactly the confirmed videos, or ask again when that set has changed."""
    if not ids:
        return _approve_selected_page(request, form, ids)
    settings, conn = get_settings(request), get_db(request)
    result = routes_videos.approve_selected(
        settings, conn, ids, token=form.get("token", ""), actor="user"
    )
    if result is not None:
        return _approve_selected_page(
            request, form, ids, count=result.approved, skipped=result.skipped
        )
    plan = routes_videos.plan_selected_approval(settings, conn, ids)
    return _approve_selected_page(
        request,
        form,
        ids,
        count=len(plan.ready),
        skipped=plan.skipped,
        token=plan.token,
        changed=True,
        status_code=status.HTTP_409_CONFLICT,
    )


def _rejection_context(
    request: Request, form: Mapping[str, str], selection: tuple[str, ...] | None
) -> dict[str, object]:
    """The filter a bulk reject names and returns to.  Refuses a bad one before any write."""
    class_filter, artist_id = _bulk_filter(form.get("class", ""), form.get("artist_id", ""))
    artist = str(_artist_row(get_db(request), artist_id)["name"]) if artist_id is not None else ""
    keep = _set_params({key: form.get(key, "") for key in _REVIEW_KEYS})
    everything = selection is None
    return {
        "title": "Reject all" if everything else "Reject selected",
        "action": f"/ui/review/{'reject-all' if everything else 'reject-selected/confirm'}",
        "selection": selection,
        "content_class": class_filter or "",
        "artist": artist,
        "keep": keep,
        "review_url": _ui_url("/ui/review", keep),
        "videos_url": _ui_url("/ui/videos", {"artist_id": artist_id}),
    }


def _rejection_page(
    request: Request,
    context: Mapping[str, object],
    *,
    count: int = 0,
    skipped: tuple[routes_videos.SkippedVideo, ...] = (),
    token: str | None = None,
    changed: bool = False,
    status_code: int = 200,
) -> HTMLResponse:
    """The confirmation (``token`` set) or the report (``token`` is ``None``)."""
    return templates.TemplateResponse(
        request=request,
        name="reject_bulk.html",
        status_code=status_code,
        context={
            "done": token is None,
            "token": token,
            "changed": changed,
            "count": count,
            "matched": count + len(skipped),
            "skipped": skipped,
            **context,
        },
    )


@router.get(
    "/review/reject-all", response_class=HTMLResponse, dependencies=[Depends(require_ui_auth)]
)
def reject_all_page(
    request: Request,
    content_class: str = Query(default="", alias="class"),
    artist_id: str = "",
    page: PageNumber = 1,
    changed: bool = False,
) -> HTMLResponse:
    """Show how many videos "Reject all" would reject.  Changes nothing."""
    form = {"class": content_class, "artist_id": artist_id, "page": str(page)}
    context = _rejection_context(request, form, None)
    class_filter, artist = _bulk_filter(content_class, artist_id)
    plan = routes_videos.plan_bulk_rejection(
        get_db(request), class_filter=class_filter, artist_id=artist
    )
    return _rejection_page(
        request, context, count=len(plan.ready), token=plan.token, changed=changed
    )


@router.post("/review/reject-all", dependencies=[Depends(require_ui_auth)])
def reject_all_form(request: Request, form: FormFields) -> Response:
    """Reject exactly the confirmed videos, or ask again when that set has changed."""
    context = _rejection_context(request, form, None)
    class_filter, artist = _bulk_filter(form.get("class", ""), form.get("artist_id", ""))
    result = routes_videos.reject_pending(
        get_db(request),
        token=form.get("token", ""),
        class_filter=class_filter,
        artist_id=artist,
        actor="user",
    )
    if result is None:
        again = {key: form.get(key, "") for key in _REVIEW_KEYS} | {"changed": "true"}
        return RedirectResponse(
            url=_ui_url("/ui/review/reject-all", again), status_code=status.HTTP_303_SEE_OTHER
        )
    return _rejection_page(request, context, count=result.rejected, skipped=result.skipped)


@router.post(
    "/review/reject-selected",
    response_class=HTMLResponse,
    dependencies=[Depends(require_ui_auth)],
)
def reject_selected_page(request: Request, form: FormFields, ids: SelectedIds) -> HTMLResponse:
    """Show how many ticked videos would be rejected.  Changes nothing."""
    context = _rejection_context(request, form, ids)
    if not ids:
        return _rejection_page(request, context)
    plan = routes_videos.plan_selected_rejection(get_db(request), ids)
    return _rejection_page(
        request, context, count=len(plan.ready), skipped=plan.skipped, token=plan.token
    )


@router.post(
    "/review/reject-selected/confirm",
    response_class=HTMLResponse,
    dependencies=[Depends(require_ui_auth)],
)
def reject_selected_form(request: Request, form: FormFields, ids: SelectedIds) -> HTMLResponse:
    """Reject exactly the confirmed videos, or ask again when that set has changed."""
    context = _rejection_context(request, form, ids)
    if not ids:
        return _rejection_page(request, context)
    conn = get_db(request)
    result = routes_videos.reject_selected(conn, ids, token=form.get("token", ""), actor="user")
    if result is not None:
        return _rejection_page(request, context, count=result.rejected, skipped=result.skipped)
    plan = routes_videos.plan_selected_rejection(conn, ids)
    return _rejection_page(
        request,
        context,
        count=len(plan.ready),
        skipped=plan.skipped,
        token=plan.token,
        changed=True,
        status_code=status.HTTP_409_CONFLICT,
    )


@router.post("/review/{video_id}/approve", dependencies=[Depends(require_ui_auth)])
def approve_video_form(request: Request, video_id: str, form: FormFields) -> RedirectResponse:
    """Approve one candidate from the review queue."""
    routes_videos.approve_video(get_db(request), video_id, actor="user")
    return RedirectResponse(url=_return_url(form), status_code=status.HTTP_303_SEE_OTHER)


@router.post("/review/{video_id}/reject", dependencies=[Depends(require_ui_auth)])
def reject_video_form(request: Request, video_id: str, form: FormFields) -> RedirectResponse:
    """Reject one candidate from the review queue."""
    routes_videos.reject_video(get_db(request), video_id, actor="user")
    return RedirectResponse(url=_return_url(form), status_code=status.HTTP_303_SEE_OTHER)


@router.get("/videos", response_class=HTMLResponse, dependencies=[Depends(require_ui_auth)])
def videos_page(
    request: Request,
    artist_id: str = "",
    video_id: str = "",
    album: str = "",
    track_id: str = "",
    page: PageNumber = 1,
) -> HTMLResponse:
    """Every discovered video, filterable, with its status, score and the link-to-track action."""
    conn = get_db(request)
    artist = _id_filter(artist_id, "artist_id")
    track = _id_filter(track_id, "track_id")
    number, last, total, rows = _fetch_page(
        lambda offset: routes_videos.select_videos(
            conn,
            artist_id=artist,
            video_id=video_id or None,
            album=album or None,
            track_ref_id=track,
            limit=VIDEOS_PAGE_SIZE,
            offset=offset,
        ),
        page,
        VIDEOS_PAGE_SIZE,
    )
    videos = [routes_videos.video_payload(row) for row in rows]
    artist_ids = sorted({int(row["artist_id"]) for row in rows})
    tracks_by_artist: dict[int, list[dict[str, object]]] = {}
    for owner_id in artist_ids:
        track_rows = conn.execute(
            "SELECT id, title, album_title FROM track_ref WHERE artist_id = ? "
            "ORDER BY album_title, absolute_track_number, title",
            (owner_id,),
        ).fetchall()
        tracks_by_artist[owner_id] = [
            {
                "id": int(track["id"]),
                "title": str(track["title"]),
                "album_title": str(track["album_title"]) if track["album_title"] else None,
            }
            for track in track_rows
        ]
    filters: dict[str, object] = {
        "artist_id": artist,
        "video_id": video_id,
        "album": album,
        "track_id": track,
    }
    selected_artist = (
        {"id": artist, "name": str(_artist_row(conn, artist)["name"])}
        if artist is not None
        else None
    )
    track_row = (
        conn.execute("SELECT title FROM track_ref WHERE id = ?", (track,)).fetchone()
        if track is not None
        else None
    )
    return templates.TemplateResponse(
        request=request,
        name="videos.html",
        context={
            "videos": videos,
            "total": total,
            "tracks_by_artist": tracks_by_artist,
            "artist": selected_artist,
            "track_title": str(track_row["title"]) if track_row is not None else "",
            "video_id": video_id,
            "album": album,
            "filtered": bool(_set_params(filters)),
            "pager": _pager("/ui/videos", filters, number, last),
            "keep": {"view": "videos", **_set_params({**filters, "page": number})},
        },
    )


@router.post("/videos/{video_id}/relink", dependencies=[Depends(require_ui_auth)])
def relink_video_form(request: Request, video_id: str, form: FormFields) -> RedirectResponse:
    """Handle the link-to-track form (urlencoded; no multipart dependency needed)."""
    raw_track_id = form.get("track_ref_id", "")
    if not raw_track_id.isdigit():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="track_ref_id required"
        )
    routes_videos.relink_video(
        get_db(request),
        video_id,
        int(raw_track_id),
        actor="user",
        settings=get_settings(request),
    )
    return RedirectResponse(
        url=_return_url({**form, "view": "videos"}), status_code=status.HTTP_303_SEE_OTHER
    )


def _job_videos(
    conn: sqlite3.Connection, jobs: list[dict[str, object]]
) -> dict[str, dict[str, object]]:
    """Title and artist of the videos the listed jobs name, by video id."""
    ids: set[str] = set()
    for job in jobs:
        payload = job["payload"]
        video_id = payload.get("video_id") if isinstance(payload, dict) else None
        if isinstance(video_id, str):
            ids.add(video_id)
    if not ids:
        return {}
    marks = ", ".join("?" for _ in ids)
    rows = conn.execute(
        "SELECT v.video_id, v.title, v.artist_id, a.name FROM video v "
        f"JOIN artist a ON a.id = v.artist_id WHERE v.video_id IN ({marks})",
        tuple(sorted(ids)),
    ).fetchall()
    return {
        str(row["video_id"]): {
            "title": str(row["title"]),
            "artist_id": int(row["artist_id"]),
            "artist": str(row["name"]),
        }
        for row in rows
    }


@router.get("/jobs", response_class=HTMLResponse, dependencies=[Depends(require_ui_auth)])
def jobs_page(request: Request, job_id: str = "", video_id: str = "") -> HTMLResponse:
    """The download queue: pacing state, per-job state, retry/cancel and check-now."""
    conn = get_db(request)
    settings = get_settings(request)
    clauses = ["type = 'download'"]
    parameters: list[object] = []
    job = _id_filter(job_id, "job_id")
    if job is not None:
        clauses.append("id = ?")
        parameters.append(job)
    if video_id:
        clauses.append(
            "CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.video_id') "
            "END = ?"
        )
        parameters.append(video_id)
    rows = conn.execute(
        "SELECT id, type, state, payload_json, attempts, max_attempts, priority, "
        "next_attempt_at, log_path, error, created_at, updated_at FROM job "
        f"WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT 200",
        tuple(parameters),
    ).fetchall()
    jobs = [routes_queue.job_payload(row) for row in rows]
    artists = conn.execute(
        "SELECT a.id, a.name, COUNT(v.video_id) AS pending FROM artist a "
        "JOIN video v ON v.artist_id = a.id "
        "WHERE v.status IN ('discovered', 'queued') "
        "AND v.decision IN ('auto', 'approved') "
        "GROUP BY a.id ORDER BY a.name"
    ).fetchall()
    return templates.TemplateResponse(
        request=request,
        name="jobs.html",
        context={
            "jobs": jobs,
            "job_videos": _job_videos(conn, jobs),
            "filtered": job is not None or bool(video_id),
            "artists": [
                {"id": int(row["id"]), "name": str(row["name"]), "pending": int(row["pending"])}
                for row in artists
            ],
            "paused": download.paused(conn),
            "pause_reason": download.pause_reason(conn),
            "quiet_hours": settings.quiet_hours,
            "concurrency": settings.concurrency,
            "sweep_cron": settings.sweep_cron,
            "max_per_hour": settings.max_downloads_per_hour,
            "downloaded_last_hour": download.downloads_in_last_hour(conn),
        },
    )


@router.post("/jobs/pause", dependencies=[Depends(require_ui_auth)])
def pause_jobs_form(request: Request) -> RedirectResponse:
    """Pause the queue (in-flight downloads continue)."""
    conn = get_db(request)
    download.pause_queue(conn, actor="user")
    conn.commit()
    return RedirectResponse(url="/ui/jobs", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/jobs/resume", dependencies=[Depends(require_ui_auth)])
def resume_jobs_form(request: Request) -> RedirectResponse:
    """Resume the queue."""
    conn = get_db(request)
    download.resume_queue(conn, actor="user")
    conn.commit()
    return RedirectResponse(url="/ui/jobs", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/jobs/{job_id}/retry", dependencies=[Depends(require_ui_auth)])
def retry_job_form(request: Request, job_id: int) -> RedirectResponse:
    """Grant one more attempt to a failed job."""
    routes_queue.retry_job(get_db(request), job_id, settings=get_settings(request), actor="user")
    return RedirectResponse(url="/ui/jobs", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/jobs/{job_id}/cancel", dependencies=[Depends(require_ui_auth)])
def cancel_job_form(request: Request, job_id: int) -> RedirectResponse:
    """Cancel a queued job or terminate a running download."""
    routes_queue.cancel_job(get_db(request), job_id, actor="user")
    return RedirectResponse(url="/ui/jobs", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/jobs/sweep", dependencies=[Depends(require_ui_auth)])
def sweep_jobs_form(request: Request, form: FormFields) -> RedirectResponse:
    """Check now: enqueue one artist's approved videos (or every artist's)."""
    raw_artist = form.get("artist_id", "")
    conn = get_db(request)
    artist_ids = [int(raw_artist)] if raw_artist.isdigit() else None
    videos = download.downloadable_videos(conn, artist_ids=artist_ids)
    download.enqueue_download_jobs(conn, videos)
    return RedirectResponse(url="/ui/jobs", status_code=status.HTTP_303_SEE_OTHER)


# --------------------------------------------------------------------------- M4 pages


def next_sweep_at(settings: Settings) -> str | None:
    """The next fire time of ``VIBARR_SWEEP_CRON`` in the configured timezone."""
    from apscheduler.triggers.cron import CronTrigger

    try:
        trigger = CronTrigger.from_crontab(settings.sweep_cron, timezone=settings.timezone)
        upcoming = trigger.get_next_fire_time(None, datetime.now(UTC))
    except (ValueError, TypeError):
        return None
    return upcoming.strftime("%Y-%m-%d %H:%M %Z") if upcoming is not None else None


def base_context(request: Request) -> dict[str, object]:
    """Context shared by the pages that show the Plex banner."""
    banner = [dict(failure) for failure in plex_refresh.recent_failures(get_db(request), limit=5)]
    return {"plex_banner": banner}


def _settings_groups(
    store: SettingsStore, form: Mapping[str, str] | None, errors: Mapping[str, str]
) -> list[dict[str, object]]:
    """The settings in page order, grouped, with what each input should hold."""
    groups: dict[str, list[dict[str, object]]] = {}
    for entry in store.describe():
        name = str(entry["name"])
        text = to_text(entry["value"])
        if form is not None and entry["editable"]:
            text = form.get(name, text)
        unused = entry["saved_unused"]
        groups.setdefault(str(entry["group"]), []).append(
            {
                **entry,
                "text": text,
                "default_text": to_text(entry["default"]),
                "unused_text": None if unused is None else to_text(unused),
                "error": errors.get(name),
            }
        )
    return [
        {
            "name": group,
            "rows": rows,
            "advanced": group == ADVANCED_GROUP,
            "has_error": any(row["error"] for row in rows),
        }
        for group, rows in groups.items()
    ]


def _settings_page(
    request: Request,
    *,
    form: Mapping[str, str] | None = None,
    errors: Mapping[str, str] | None = None,
    saved: bool = False,
    stale: bool = False,
    status_code: int = 200,
) -> HTMLResponse:
    conn = get_db(request)
    settings = get_settings(request)
    store = get_store(request)
    failures = [dict(failure) for failure in plex_refresh.recent_failures(conn)]
    context: dict[str, object] = {
        **base_context(request),
        "settings": settings,
        "groups": _settings_groups(store, form, errors or {}),
        "version": store.version,
        "problems": store.problems,
        "errors": errors,
        "saved": saved,
        "stale": stale,
        "paused": download.paused(conn),
        "downloaded_last_hour": download.downloads_in_last_hour(conn),
        "next_sweep": next_sweep_at(settings),
        "plex_enabled": plex_refresh.enabled(settings),
        "plex_section_id": settings.plex_section_id,
        "plex_placements": len(plex_refresh.placed_artist_ids(conn)),
        "plex_failures": failures,
    }
    return templates.TemplateResponse(
        request=request, name="settings.html", context=context, status_code=status_code
    )


@router.get("/settings", response_class=HTMLResponse, dependencies=[Depends(require_ui_auth)])
def settings_page(request: Request, saved: bool = False) -> HTMLResponse:
    """The behaviour settings, queue pacing, the sweep schedule and Plex refresh health."""
    return _settings_page(request, saved=saved)


def _confirm_settings_page(
    request: Request, change: Change, form: Mapping[str, str]
) -> HTMLResponse:
    """Show what a stricter track-match rule would remove.  Nothing has been saved."""
    store = get_store(request)
    reset = form.get("reset", "")
    keep = {"seen": store.version}
    if reset:
        keep["reset"] = reset
    else:
        keep.update({name: to_text(new) for name, (_, new) in change.changed.items()})
    return templates.TemplateResponse(
        request=request,
        name="settings_confirm.html",
        context={
            "changes": [
                (SPECS[name].label, to_text(old), to_text(new))
                for name, (old, new) in change.changed.items()
            ],
            "removal": change.removal,
            "token": change.token,
            "again": bool(form.get("confirm")),
            "keep": keep,
        },
    )


@router.post("/settings", dependencies=[Depends(require_ui_auth)])
def save_settings_form(request: Request, form: FormFields) -> Response:
    """Save the submitted settings, reset one, or ask first when files may be deleted."""
    store = get_store(request)
    reset = form.get("reset", "")
    changes: dict[str, object] = (
        {reset: None} if reset else {name: form[name] for name in RUNTIME_FIELDS if name in form}
    )
    change = store.apply(
        get_db(request),
        changes,
        actor="user",
        confirm=form.get("confirm") or None,
        seen=form.get("seen", ""),
    )
    if change.status == "saved":
        return RedirectResponse(
            url="/ui/settings?saved=true", status_code=status.HTTP_303_SEE_OTHER
        )
    if change.status == "confirm":
        return _confirm_settings_page(request, change, form)
    if change.status == "stale":
        return _settings_page(request, stale=True, status_code=status.HTTP_409_CONFLICT)
    return _settings_page(
        request,
        form=form,
        errors=change.errors,
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
    )


@router.post("/settings/plex-refresh", dependencies=[Depends(require_ui_auth)])
def refresh_plex_form(request: Request) -> RedirectResponse:
    """Queue one Plex refresh pass from the settings page."""
    from vibarr.api.routes_plex import enqueue_refresh

    enqueue_refresh(get_db(request), get_settings(request))
    return RedirectResponse(url="/ui/settings", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/dryrun", response_class=HTMLResponse, dependencies=[Depends(require_ui_auth)])
def dryrun_page(request: Request) -> HTMLResponse:
    """Every pending video's exact target filename and absolute path, per mode."""
    conn = get_db(request)
    settings = get_settings(request)
    entries = [entry.as_dict() for entry in download.dry_run(settings, conn)]
    context: dict[str, object] = {
        **base_context(request),
        "videos": entries,
        "modes": list(download.PLACEMENT_MODES),
        "configured_mode": str(settings.output_mode),
        "total": len(entries),
    }
    return templates.TemplateResponse(request=request, name="dryrun.html", context=context)


@redirect_router.get("/", include_in_schema=False)
@redirect_router.get("/ui", include_in_schema=False)
@redirect_router.get("/ui/", include_in_schema=False)
def landing_redirect() -> RedirectResponse:
    """Send the bare root and ``/ui`` to the Library page; the target keeps its Basic auth."""
    return RedirectResponse(url="/ui/library", status_code=status.HTTP_307_TEMPORARY_REDIRECT)
