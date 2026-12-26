"""The MCP endpoint and its tools (VIBARR-18 M3, plan M1-M14 and D1)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

import anyio
import httpx2
from fastapi.testclient import TestClient
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult
from test_ui_review_navigation import V1, V2, V3, V4, V5, make_settings, seed

from vibarr import db
from vibarr.api.app import create_app
from vibarr.config import Settings, load_settings

KEY = {"X-Api-Key": "test-api-key"}
PENDING = {V1, V2, V3, V4, V5}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}
ACCEPT = {"Accept": "application/json, text/event-stream"}


def with_client(
    settings: Settings, body: Callable[[Client], Awaitable[None]], *, mode: str = "auto"
) -> None:
    """Run ``body`` with an MCP client that goes through HTTP, the key and the middleware."""

    async def main() -> None:
        app = create_app(settings)
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), headers=KEY) as http,
        ):
            link = streamable_http_client("http://nas.test:8484/mcp", http_client=http)
            async with Client(link, mode=mode) as client:
                await body(client)

    anyio.run(main)


def seeded(tmp_path: Path) -> Settings:
    settings = make_settings(tmp_path)
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    seed(conn)
    conn.close()
    return settings


def data(result: CallToolResult) -> dict[str, object]:
    assert not result.is_error, result.content
    assert result.structured_content is not None
    return result.structured_content


def error(result: CallToolResult) -> str:
    assert result.is_error, result.structured_content
    return " ".join(getattr(block, "text", "") for block in result.content)


def test_the_endpoint_needs_the_api_key(tmp_path: Path) -> None:
    app = create_app(seeded(tmp_path))
    with TestClient(app, headers=ACCEPT) as client:
        assert client.post("/mcp", json=INITIALIZE).status_code == 401
        wrong = client.post("/mcp", json=INITIALIZE, headers={"X-Api-Key": "wrong"})
        assert wrong.status_code == 401
        assert client.get("/mcp", headers=KEY).status_code == 405
        assert client.post("/mcp", json=INITIALIZE, headers=KEY).status_code == 200

    unset = load_settings(
        {
            "VIBARR_DB_PATH": str(tmp_path / "other" / "vibarr.db"),
            "VIBARR_MUSIC_DIR": str(tmp_path / "music"),
            "VIBARR_MUSICVIDEOS_DIR": str(tmp_path / "musicvideos"),
        }
    )
    closed = create_app(unset)
    with TestClient(closed, headers=ACCEPT) as client:
        assert client.post("/mcp", json=INITIALIZE, headers=KEY).status_code == 503
        assert closed.state.mcp_manager is None


def test_browser_origins_are_refused(tmp_path: Path) -> None:
    with TestClient(create_app(seeded(tmp_path)), headers={**ACCEPT, **KEY}) as client:
        response = client.post("/mcp", json=INITIALIZE, headers={"Origin": "http://evil.test"})
        assert response.status_code == 403


def test_read_tools_filter_and_page(tmp_path: Path) -> None:
    async def body(client: Client) -> None:
        artists = data(await client.call_tool("list_artists", {"q": "two"}))
        assert artists["filters"] == {"q": "two", "enabled": None}
        assert artists["total"] == 1
        assert [artist["name"] for artist in artists["artists"]] == ["Artist Two"]

        videos = data(
            await client.call_tool(
                "list_videos",
                {"artist_id": 1, "content_class": "official_lyric", "limit": 1, "offset": 1},
            )
        )
        assert videos["total"] == 2
        assert videos["filters"] == {
            "artist_id": 1,
            "status": None,
            "decision": None,
            "content_class": "official_lyric",
            "error_class": None,
            "album": None,
            "track_ref_id": None,
            "pending": False,
        }
        (summary,) = videos["videos"]
        assert summary["video_id"] == V3
        assert summary["obtained"] is False
        assert "signals" not in summary
        assert "path" not in summary

        one = data(await client.call_tool("get_video", {"video_id": V1}))
        assert one["video"]["video_id"] == V1
        assert "signals" in one["video"]

        tracks = data(await client.call_tool("list_tracks", {"artist_id": 1, "q": "two"}))
        assert [track["track_ref_id"] for track in tracks["tracks"]] == [102]

        missing = await client.call_tool("get_video", {"video_id": "nope"})
        assert "video not found" in error(missing)

    with_client(seeded(tmp_path), body)


def test_the_app_can_start_twice(tmp_path: Path) -> None:
    app = create_app(seeded(tmp_path))
    for _ in range(2):
        with TestClient(app, headers={**ACCEPT, **KEY}) as client:
            response = client.post("/mcp", json=INITIALIZE)
            assert response.status_code == 200
            assert response.json()["result"]["serverInfo"]["name"] == "vibarr"
