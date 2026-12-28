"""The MCP endpoint and its tools (VIBARR-18 M3, plan M1-M14 and D1)."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from pathlib import Path

import anyio
import httpx2
import pytest
from fastapi.testclient import TestClient
from m3_fixtures import album_dir, connect, m3_settings, seed_library
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult
from test_runtime_settings import A, B, C, add_video, seed_removal, share_file
from test_runtime_settings import make_settings as removal_settings
from test_ui_review_navigation import V1, V2, V3, V4, V5, make_settings, seed

from vibarr import channels, db, download, track_rule
from vibarr.api import mcp_tools
from vibarr.api.app import create_app
from vibarr.config import RUNTIME_FIELDS, Settings, load_settings

KEY = {"X-Api-Key": "test-api-key"}
PENDING = {V1, V2, V3, V4, V5}
VIDEO_ID = "aaaaaaaaaa1"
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
CHANNEL = "UC" + "a" * 22
GATED = {"approve_all_pending", "delete_video", "relink_video", "sync", "update_settings"}
READ = {"list_artists", "list_videos", "get_video", "list_tracks", "queue_status", "get_settings"}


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


def rows(settings: Settings, sql: str) -> list[tuple[object, ...]]:
    conn = db.connect(settings.db_path)
    found = [tuple(row) for row in conn.execute(sql).fetchall()]
    conn.close()
    return found


def run_sql(settings: Settings, sql: str) -> None:
    conn = db.connect(settings.db_path)
    conn.execute(sql)
    conn.close()


def dump(settings: Settings) -> list[str]:
    conn = db.connect(settings.db_path)
    lines = list(conn.iterdump())
    conn.close()
    return lines


def events(settings: Settings, kind: str) -> list[dict[str, object]]:
    conn = db.connect(settings.db_path)
    found = [
        json.loads(str(row[0]))
        for row in conn.execute(
            "SELECT payload_json FROM event WHERE kind = ? ORDER BY id", (kind,)
        ).fetchall()
    ]
    conn.close()
    return found


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_an_mcp_client_lists_tools_reads_and_makes_a_gated_write(tmp_path: Path, mode: str) -> None:
    settings = seeded(tmp_path)

    async def body(client: Client) -> None:
        tools = (await client.list_tools()).tools
        assert len(tools) == 18

        queue = data(await client.call_tool("list_videos", {"pending": True}))
        assert {video["video_id"] for video in queue["videos"]} == PENDING

        before = dump(settings)
        everything = {"content_class": None, "artist_id": None}
        asked = data(await client.call_tool("approve_all_pending", everything))
        assert asked["status"] == "confirm_required"
        assert dump(settings) == before
        counted = {video["video_id"] for video in asked["would_approve"]["shown"]}
        assert asked["would_approve"]["total"] == len(counted) > 0
        assert asked["matched"] == len(counted) + asked["would_skip"]["total"]

        done = data(
            await client.call_tool(
                "approve_all_pending", {**everything, "confirm": asked["confirm"]}
            )
        )
        assert (done["status"], done["approved"]) == ("done", len(counted))
        approved = rows(settings, "SELECT video_id FROM video WHERE decision = 'approved'")
        assert {str(row[0]) for row in approved} == counted

    with_client(settings, body, mode=mode)


def test_gated_tools_are_marked_and_need_their_filters(tmp_path: Path) -> None:
    async def body(client: Client) -> None:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        confirming = {
            name for name, tool in tools.items() if "confirm" in tool.input_schema["properties"]
        }
        destructive = {
            name
            for name, tool in tools.items()
            if tool.annotations is not None and tool.annotations.destructive_hint
        }
        read_only = {
            name
            for name, tool in tools.items()
            if tool.annotations is not None and tool.annotations.read_only_hint
        }
        assert confirming == destructive == GATED
        assert read_only == READ
        required = set(tools["approve_all_pending"].input_schema["required"])
        assert required == {"content_class", "artist_id"}
        assert tools["sync"].input_schema["required"] == ["artist_id"]

    with_client(seeded(tmp_path), body)


def test_single_video_tools_act_like_the_api(tmp_path: Path) -> None:
    by_tool = seeded(tmp_path / "tool")
    by_rest = seeded(tmp_path / "rest")
    for settings in (by_tool, by_rest):
        run_sql(settings, f"UPDATE video SET status = 'failed' WHERE video_id = '{V4}'")
    steps = (("approve", V1), ("reject", V2), ("ignore", V3), ("retry", V4))

    async def body(client: Client) -> None:
        for action, video_id in steps:
            result = data(await client.call_tool(f"{action}_video", {"video_id": video_id}))
            assert result["status"] == "done"
            assert result["video"]["video_id"] == video_id
            if action == "retry":
                assert result["job_created"] is True
        refused = await client.call_tool("retry_video", {"video_id": V5})
        assert "only failed or ignored videos can be retried (status is 'discovered')" in error(
            refused
        )

    with_client(by_tool, body)
    with TestClient(create_app(by_rest), headers=KEY) as client:
        for action, video_id in steps:
            assert client.post(f"/api/videos/{video_id}/{action}").status_code == 200

    for sql in (
        "SELECT video_id, status, decision, error_class, error_message FROM video ORDER BY 1",
        "SELECT video_id, status, decided_by FROM candidate ORDER BY 1",
        "SELECT type, payload_json, state, priority FROM job ORDER BY id",
    ):
        assert rows(by_tool, sql) == rows(by_rest, sql), sql


def test_an_agents_decision_is_kept_like_a_humans(tmp_path: Path) -> None:
    settings = seeded(tmp_path)
    run_sql(settings, f"UPDATE video SET status = 'failed' WHERE video_id = '{V4}'")

    async def body(client: Client) -> None:
        data(await client.call_tool("reject_video", {"video_id": V1}))
        data(await client.call_tool("retry_video", {"video_id": V4}))

    with_client(settings, body)
    decided = rows(
        settings,
        "SELECT video_id, decided_by FROM candidate WHERE decided_by IS NOT NULL ORDER BY 1",
    )
    assert decided == [(V1, "user"), (V4, "user")]
    conn = db.connect(settings.db_path)
    assert track_rule.human_decided(conn, V1)
    conn.close()
    for kind in ("video_rejected", "video_retried"):
        assert [event["actor"] for event in events(settings, kind)] == ["mcp"]


def test_bulk_approve_refuses_stale_or_unclear_calls(tmp_path: Path) -> None:
    settings = seeded(tmp_path)
    everything = {"content_class": None, "artist_id": None}

    async def body(client: Client) -> None:
        asked = data(await client.call_tool("approve_all_pending", everything))
        gone = asked["would_approve"]["shown"][0]["video_id"]
        run_sql(settings, f"UPDATE video SET status = 'ignored' WHERE video_id = '{gone}'")
        before = dump(settings)

        again = data(
            await client.call_tool(
                "approve_all_pending", {**everything, "confirm": asked["confirm"]}
            )
        )
        assert again["status"] == "confirm_required"
        assert again["message"] == mcp_tools.ASK_AGAIN
        assert again["would_approve"]["total"] == asked["would_approve"]["total"] - 1
        assert again["confirm"] != asked["confirm"]

        misspelt = await client.call_tool("approve_all_pending", {"artist": 1})
        assert misspelt.is_error
        assert dump(settings) == before

    with_client(settings, body)


def test_relink_shows_the_move_first(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings, with_track=False)
    outcome = download.download_video(settings, conn, VIDEO_ID)
    assert outcome.path is not None
    album = album_dir(settings)
    album.mkdir(parents=True, exist_ok=True)
    track = album / "Artist One - Album One - 01 - Song One.flac"
    track.write_bytes(b"fLaC")
    conn.execute(
        "INSERT INTO track_ref (id, artist_id, title, title_variants, album_title, album_year, "
        "duration_ms, absolute_track_number, filename, path, created_at, updated_at) "
        "VALUES (7, 1, 'Song One', '[]', 'Album One', 2010, 214000, 1, ?, ?, 'now', 'now')",
        (track.name, str(track)),
    )
    seed_library(conn, settings, artist_id=2, artist_name="Artist Two", video_id="zzzzzzzzzz1")
    other = conn.execute("SELECT id FROM track_ref WHERE artist_id = 2").fetchone()[0]
    conn.close()
    expected = album / "Artist One - Album One - 01 - Song One - Song One-video.mp4"

    async def body(client: Client) -> None:
        before = dump(settings)
        call = {"video_id": VIDEO_ID, "track_ref_id": 7}
        asked = data(await client.call_tool("relink_video", call))
        assert asked["status"] == "confirm_required"
        assert asked["video"]["video_id"] == VIDEO_ID
        assert asked["new_track"] == {"track_ref_id": 7, "title": "Song One", "album": "Album One"}
        assert asked["may_move_file"] is True
        assert dump(settings) == before
        assert outcome.path is not None and outcome.path.is_file()

        done = data(await client.call_tool("relink_video", {**call, "confirm": asked["confirm"]}))
        assert done["video"]["track_ref_id"] == 7
        assert expected.is_file()
        assert not outcome.path.exists()

        foreign = await client.call_tool(
            "relink_video", {"video_id": VIDEO_ID, "track_ref_id": other}
        )
        assert "track belongs to a different artist" in error(foreign)

    with_client(settings, body)


def test_delete_shows_the_files_first(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="global")
    conn = connect(settings)
    seed_library(conn, settings)
    path = download.download_video(settings, conn, VIDEO_ID).path
    conn.close()
    assert path is not None

    async def body(client: Client) -> None:
        before, files = dump(settings), _files(settings)
        asked = data(await client.call_tool("delete_video", {"video_id": VIDEO_ID}))
        assert asked["status"] == "confirm_required"
        assert asked["video"]["video_id"] == VIDEO_ID
        listed = {item["file"] for item in asked["would_delete"]["shown"]}
        assert path.relative_to(settings.musicvideos_dir).as_posix() in listed
        assert asked["bytes_to_free"] > 0
        assert str(tmp_path) not in json.dumps(asked)
        wrong = data(
            await client.call_tool("delete_video", {"video_id": VIDEO_ID, "confirm": "wrong"})
        )
        assert wrong["message"] == mcp_tools.ASK_AGAIN
        assert (dump(settings), _files(settings)) == (before, files)

        call = {"video_id": VIDEO_ID, "confirm": asked["confirm"]}
        done = data(await client.call_tool("delete_video", call))
        assert (done["status"], done["already_deleted"]) == ("done", False)
        assert {item["file"] for item in done["deleted_files"]} == listed
        assert done["bytes_freed"] == asked["bytes_to_free"]
        assert not path.exists()
        again = data(await client.call_tool("delete_video", {"video_id": VIDEO_ID}))
        assert (again["status"], again["already_deleted"]) == ("done", True)

    with_client(settings, body)
    assert [event["actor"] for event in events(settings, "video_deleted")] == ["mcp"]


def test_delete_refuses_a_video_beside_a_track(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_OUTPUT_MODE="inline")
    conn = connect(settings)
    seed_library(conn, settings)
    path = download.download_video(settings, conn, VIDEO_ID).path
    conn.close()

    async def body(client: Client) -> None:
        before = dump(settings)
        refused = await client.call_tool("delete_video", {"video_id": VIDEO_ID})
        assert "outside_share" in error(refused)
        assert dump(settings) == before

    with_client(settings, body)
    assert path is not None and path.is_file()


def test_a_channel_can_be_added_by_id_or_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = seeded(tmp_path)
    resolved = "UC" + "b" * 22
    threads: list[bool] = []

    class Probe:
        def resolve(self, url: str) -> channels.ProbeResolution:
            try:
                asyncio.get_running_loop()
                threads.append(False)
            except RuntimeError:
                threads.append(True)
            return channels.ProbeResolution(channel_id=resolved, completed=True)

    monkeypatch.setattr(channels, "build_probe", lambda _settings: Probe())

    async def body(client: Client) -> None:
        by_id = data(await client.call_tool("add_channel", {"artist_id": 1, "channel": CHANNEL}))
        assert by_id["status"] == "done"
        assert by_id["channel"]["channel_id"] == CHANNEL
        assert (by_id["channel"]["source"], by_id["channel"]["verified"]) == ("override", True)

        by_url = data(
            await client.call_tool(
                "add_channel", {"artist_id": 1, "channel": "https://www.youtube.com/@artist"}
            )
        )
        assert by_url["channel"]["channel_id"] == resolved
        assert threads == [True]

        wrong = await client.call_tool(
            "add_channel", {"artist_id": 1, "channel": "https://example.test/x"}
        )
        assert "not a YouTube channel URL" in error(wrong)

    with_client(settings, body)


def _removal(tmp_path: Path, **overrides: str) -> Settings:
    settings = removal_settings(
        tmp_path,
        VIBARR_LIDARR_URL="http://lidarr.test",
        VIBARR_LIDARR_API_KEY="k",
        **overrides,
    )
    conn = connect(settings)
    seed_removal(conn, settings)
    conn.close()
    return settings


def _files(settings: Settings) -> list[str]:
    return sorted(str(path) for path in settings.musicvideos_dir.rglob("*") if path.is_file())


@pytest.mark.parametrize("artist_id", [None, 1])
def test_sync_shows_what_it_may_delete_first(tmp_path: Path, artist_id: int | None) -> None:
    settings = _removal(tmp_path)
    job_type = "sync_artists" if artist_id is None else "sync_tracks"

    async def body(client: Client) -> None:
        files = _files(settings)
        asked = data(await client.call_tool("sync", {"artist_id": artist_id}))
        assert asked["status"] == "confirm_required"
        listed = {item["video_id"] for item in asked["may_delete"]["shown"]}
        assert B in listed
        assert not {A, C} & listed
        assert rows(settings, "SELECT * FROM job") == []
        assert events(settings, "sync_requested") == []

        conn = db.connect(settings.db_path)
        for number in range(51):
            name = f"stray{number:02d}"
            add_video(
                conn,
                f"cccccccc{number:03d}",
                f"Artist One - {name}",
                path=share_file(settings, name),
            )
        conn.close()
        files = _files(settings)

        more = data(
            await client.call_tool("sync", {"artist_id": artist_id, "confirm": asked["confirm"]})
        )
        assert more["status"] == "confirm_required"
        assert more["may_delete"]["total"] == len(more["may_delete"]["shown"]) == len(listed) + 51

        started = data(
            await client.call_tool("sync", {"artist_id": artist_id, "confirm": more["confirm"]})
        )
        assert started["status"] == "queued"
        assert rows(settings, "SELECT id, type FROM job") == [(started["job_id"], job_type)]
        (event,) = events(settings, "sync_requested")
        assert (event["actor"], event["job_id"]) == ("mcp", started["job_id"])
        assert _files(settings) == files

    with_client(settings, body)


def test_sync_with_the_rule_off_still_asks(tmp_path: Path) -> None:
    settings = _removal(tmp_path, VIBARR_REQUIRE_TRACK_MATCH="false")

    async def body(client: Client) -> None:
        asked = data(await client.call_tool("sync", {"artist_id": None}))
        assert (asked["status"], asked["rule_on"]) == ("confirm_required", False)
        assert asked["may_delete"] == asked["may_reject"] == {"total": 0, "shown": []}
        assert rows(settings, "SELECT * FROM job") == []

    with_client(settings, body)


def test_the_queue_can_be_paused_and_resumed(tmp_path: Path) -> None:
    settings = seeded(tmp_path)

    async def body(client: Client) -> None:
        assert data(await client.call_tool("queue_status", {}))["paused"] is False
        assert data(await client.call_tool("pause_queue", {}))["changed"] is True
        assert data(await client.call_tool("pause_queue", {}))["changed"] is False
        assert data(await client.call_tool("queue_status", {}))["paused"] is True
        assert data(await client.call_tool("resume_queue", {}))["paused"] is False
        assert data(await client.call_tool("queue_status", {}))["paused"] is False

    with_client(settings, body)
    for kind in ("queue_paused", "queue_resumed"):
        assert [event["actor"] for event in events(settings, kind)] == ["mcp"]


def test_settings_can_be_read_and_changed(tmp_path: Path) -> None:
    settings = _removal(tmp_path, VIBARR_MAX_HEIGHT="720")
    answers: list[str] = []

    async def body(client: Client) -> None:
        async def change(values: dict[str, object], **extra: str) -> CallToolResult:
            result = await client.call_tool("update_settings", {"values": values, **extra})
            answers.append(result.model_dump_json())
            return result

        read = await client.call_tool("get_settings", {})
        answers.append(read.model_dump_json())
        assert len(data(read)["settings"]) == len(RUNTIME_FIELDS) == 24

        saved = data(await change({"concurrency": 3}))
        assert saved == {"status": "done", "changed": {"concurrency": {"old": 2, "new": 3}}}
        entries = data(await client.call_tool("get_settings", {}))["settings"]
        assert next(e for e in entries if e["name"] == "concurrency")["value"] == 3

        assert "concurrency" in error(await change({"concurrency": 0}))
        assert "max_height" in error(await change({"max_height": 1080}))

        assert data(await change({"require_track_match": False}))["status"] == "done"
        asked = data(await change({"require_track_match": True}))
        assert asked["status"] == "confirm_required"
        assert B in {item["video_id"] for item in asked["may_delete"]["shown"]}
        off = rows(
            settings, "SELECT value_json FROM setting WHERE key = 'config.require_track_match'"
        )
        assert off == [("false",)]
        done = data(await change({"require_track_match": True}, confirm=asked["confirm"]))
        assert done["status"] == "done"

    with_client(settings, body)
    for answer in answers:
        for secret in ("test-api-key", str(tmp_path), "lidarr.test", "8484"):
            assert secret not in answer


def test_the_mcp_guide_lists_every_tool(tmp_path: Path) -> None:
    guide = (Path(__file__).resolve().parent.parent / "docs" / "mcp.md").read_text(encoding="utf-8")
    assert "X-Api-Key" in guide
    assert "claude mcp add" in guide
    documented = re.findall(r"^\| `(\w+)` \|", guide, flags=re.MULTILINE)
    registered: list[str] = []

    async def body(client: Client) -> None:
        registered.extend(tool.name for tool in (await client.list_tools()).tools)

    with_client(seeded(tmp_path), body)
    assert sorted(documented) == sorted(registered)
