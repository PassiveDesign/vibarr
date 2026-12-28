"""Deleting one placed video on request (VIBARR-22)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from m3_fixtures import album_dir
from test_discovery import seed_artist, seed_channel, videos
from test_track_rule import (
    PLACED,
    PLACED_TITLE,
    discover,
    file_tree,
    listing,
    media_tree,
    place_files,
    place_unmatched,
    rows_of,
    run_sync,
    seed_candidate,
    seed_video,
    sidecars_of,
)

from vibarr import download, track_rule, worker
from vibarr.api import routes_videos
from vibarr.api.app import create_app
from vibarr.config import Settings

KEY = {"X-Api-Key": "test-api-key"}
WAITING = "bbbbbbbbbb2"


def tables(conn: sqlite3.Connection) -> dict[str, list[dict[str, object]]]:
    return {name: rows_of(conn, name) for name in ("video", "candidate", "event", "job")}


def names(result: dict[str, object]) -> set[str]:
    return {item["file"] for item in result["deleted_files"]}


def deleted_events(conn: sqlite3.Connection) -> list[dict[str, object]]:
    rows = conn.execute("SELECT payload_json FROM event WHERE kind = 'video_deleted'").fetchall()
    return [json.loads(str(row[0])) for row in rows]


def refuse_unlink(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    real_unlink = Path.unlink

    def refuse(self: Path, missing_ok: bool = False) -> None:
        if self == target:
            raise OSError("invented failure")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", refuse)


@pytest.mark.parametrize("profile", ["kodi", "plex", "plex-series"])
def test_delete_removes_the_video_and_its_sidecars_and_records_it(
    tmp_path: Path, profile: str
) -> None:
    settings, conn, path = place_unmatched(tmp_path, VIBARR_NFO_PROFILE=profile)
    other = place_files(settings, "bbbbbbbbbb1", "Keeper")
    (path.parent / "poster.jpg").write_bytes(b"artwork")
    sidecars = sidecars_of(path)
    owned = [path, *sidecars]
    size = sum(item.stat().st_size for item in owned)
    before = media_tree(settings)

    result = routes_videos.delete_video(settings, conn, PLACED)

    relative = {item.relative_to(settings.musicvideos_dir).as_posix() for item in owned}
    assert names(result) == relative
    assert (result["artist"], result["title"]) == ("Artist One", PLACED_TITLE)
    assert (result["bytes_freed"], result["already_deleted"]) == (size, False)
    gone = {f"{settings.musicvideos_dir.name}/{name}" for name in relative}
    assert media_tree(settings) == {k: v for k, v in before.items() if k not in gone}
    assert other.is_file()
    row = videos(conn)[PLACED]
    assert (row["status"], row["decision"], row["path"]) == ("rejected", "rejected", None)
    assert (row["error_class"], row["error_message"]) == (
        "owner_deleted",
        track_rule.OWNER_MESSAGE,
    )
    assert not download.archive_contains(settings.archive_path, PLACED)
    (event,) = deleted_events(conn)
    assert (event["artist"], event["title"]) == ("Artist One", PLACED_TITLE)
    assert (event["path"], event["actor"], event["bytes_freed"]) == (str(path), "user", size)
    assert set(event["sidecars"]) == {str(item) for item in sidecars}
    conn.close()


def test_every_artist_sharing_the_video_gets_a_human_rejection(tmp_path: Path) -> None:
    settings, conn, _ = place_unmatched(tmp_path)
    seed_artist(conn, artist_id=2, name="Artist Two")
    seed_candidate(conn, PLACED, PLACED_TITLE, artist_id=2)
    conn.execute(
        "UPDATE candidate SET status = 'approved', decided_by = 'user' WHERE artist_id = ?", (1,)
    )
    job = worker.enqueue(conn, "download", {"video_id": PLACED})

    routes_videos.delete_video(settings, conn, PLACED)

    rows = conn.execute(
        "SELECT artist_id, status, decided_by FROM candidate ORDER BY artist_id"
    ).fetchall()
    assert [tuple(row) for row in rows] == [(1, "rejected", "user"), (2, "rejected", "user")]
    assert track_rule.human_decided(conn, PLACED)
    state = conn.execute("SELECT state FROM job WHERE id = ?", (job,)).fetchone()
    assert state["state"] == "cancelled"
    conn.close()


@pytest.mark.parametrize(
    "reason",
    [
        "outside_share",
        "path_shared",
        "share_unavailable",
        "not_a_vibarr_video",
        "not_downloaded",
    ],
)
def test_a_refused_deletion_changes_nothing(tmp_path: Path, reason: str) -> None:
    mode = "inline" if reason == "outside_share" else "global"
    settings, conn, path = place_unmatched(tmp_path, VIBARR_OUTPUT_MODE=mode)
    video_id = PLACED
    if reason == "path_shared":
        seed_video(conn, "bbbbbbbbbb1", "Twin", status="downloaded", path=path)
    elif reason == "share_unavailable":
        settings.musicvideos_dir.rename(tmp_path / "unmounted")
    elif reason == "not_a_vibarr_video":
        real = path.with_name("elsewhere.mp4")
        path.rename(real)
        path.symlink_to(real)
    elif reason == "not_downloaded":
        video_id = WAITING
        seed_video(conn, WAITING, "Waiting")
    before = tables(conn), file_tree(tmp_path)

    with pytest.raises(HTTPException) as refused:
        routes_videos.delete_video(settings, conn, video_id)

    assert refused.value.status_code == 422
    assert f"({reason})" in str(refused.value.detail)
    assert (tables(conn), file_tree(tmp_path)) == before
    if reason != "not_downloaded":
        assert download.archive_contains(settings.archive_path, PLACED)
    conn.close()


@pytest.mark.parametrize("stuck", ["video", "sidecar"])
def test_a_file_that_cannot_be_removed_is_not_recorded_as_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stuck: str
) -> None:
    settings, conn, path = place_unmatched(tmp_path)
    target = path if stuck == "video" else path.with_suffix(".nfo")
    row, candidates = dict(videos(conn)[PLACED]), rows_of(conn, "candidate")

    with monkeypatch.context() as patched:
        refuse_unlink(patched, target)
        with pytest.raises(HTTPException) as failed:
            routes_videos.delete_video(settings, conn, PLACED)

    assert failed.value.status_code == 500
    assert f"could not remove {target.relative_to(settings.musicvideos_dir).as_posix()}" in str(
        failed.value.detail
    )
    assert path.is_file() and target.is_file()
    assert (dict(videos(conn)[PLACED]), rows_of(conn, "candidate")) == (row, candidates)
    assert deleted_events(conn) == []
    removed = conn.execute("SELECT payload_json FROM event WHERE kind = 'file_removed'").fetchall()
    assert str(target) not in {json.loads(str(item[0]))["path"] for item in removed}

    left = {
        item.relative_to(settings.musicvideos_dir).as_posix() for item in (path, *sidecars_of(path))
    }
    assert names(routes_videos.delete_video(settings, conn, PLACED)) == left
    assert videos(conn)[PLACED]["error_class"] == "owner_deleted"
    assert not path.exists()
    conn.close()


def test_repeating_the_call_changes_nothing(tmp_path: Path) -> None:
    settings, conn, _ = place_unmatched(tmp_path)
    first = routes_videos.delete_video(settings, conn, PLACED)
    before = tables(conn), file_tree(tmp_path)

    again = routes_videos.delete_video(settings, conn, PLACED)

    assert (again["artist"], again["title"]) == (first["artist"], first["title"])
    assert (again["already_deleted"], again["deleted_files"], again["bytes_freed"]) == (True, [], 0)
    assert (tables(conn), file_tree(tmp_path)) == before
    conn.close()


@pytest.mark.parametrize("has_candidate", [True, False])
def test_a_deleted_video_stays_deleted(tmp_path: Path, has_candidate: bool) -> None:
    settings, conn, path = place_unmatched(tmp_path)
    if not has_candidate:
        conn.execute("DELETE FROM candidate")
    routes_videos.delete_video(settings, conn, PLACED)
    row = dict(videos(conn)[PLACED])

    # Its track is listed: a rule rejection would be restored here.
    run_sync(settings, conn, listing(settings, "Song One"))
    assert dict(videos(conn)[PLACED]) == row
    seed_channel(conn)
    discover(settings, conn)
    assert "aaaaaaaaaa2" in videos(conn)  # the scan did store what it found
    seed_artist(conn, artist_id=2, name="Artist Two")
    seed_channel(conn, 2)
    discover(settings, conn, 2)
    run_sync(settings, conn, listing(settings, "Song One"))
    run_sync(settings, conn, listing(settings))
    with pytest.raises(HTTPException) as refused:
        routes_videos.retry_video(conn, PLACED, settings=settings)
    assert refused.value.status_code == 422
    download.sweep(settings, conn)

    assert dict(videos(conn)[PLACED]) == row
    assert not path.exists()
    conn.close()


def test_an_approval_undoes_the_deletion(tmp_path: Path) -> None:
    settings, conn, _ = place_unmatched(tmp_path)
    routes_videos.delete_video(settings, conn, PLACED)

    routes_videos.approve_video(conn, PLACED)

    row = videos(conn)[PLACED]
    assert (row["status"], row["decision"]) == ("discovered", "approved")
    assert (row["error_class"], row["error_message"]) == (None, None)
    assert download.sweep(settings, conn).new == 1
    path = Path(str(videos(conn)[PLACED]["path"]))
    assert path.is_file()
    assert routes_videos.delete_video(settings, conn, PLACED)["already_deleted"] is False
    assert not path.exists()
    conn.close()


def test_a_later_reject_keeps_the_reason(tmp_path: Path) -> None:
    settings, conn, _ = place_unmatched(tmp_path)
    routes_videos.delete_video(settings, conn, PLACED)
    routes_videos.reject_video(conn, PLACED)
    row = videos(conn)[PLACED]
    assert (row["status"], row["error_class"]) == ("rejected", "owner_deleted")
    assert row["error_message"] == track_rule.OWNER_MESSAGE
    conn.close()


def test_the_album_link_is_removed_and_frees_nothing(tmp_path: Path) -> None:
    settings, conn, path = place_unmatched(tmp_path, VIBARR_OUTPUT_MODE="symlink")
    (link,) = [item for item in album_dir(settings).iterdir() if item.is_symlink()]
    size = sum(item.stat().st_size for item in (path, *sidecars_of(path)))

    result = routes_videos.delete_video(settings, conn, PLACED)

    assert not link.is_symlink()
    assert {"file": link.name, "size_bytes": 0} in result["deleted_files"]
    assert result["bytes_freed"] == size
    conn.close()


def test_a_missing_file_is_not_reported_as_deleted(tmp_path: Path) -> None:
    settings, conn, path = place_unmatched(tmp_path)
    sidecars = {item.relative_to(settings.musicvideos_dir).as_posix() for item in sidecars_of(path)}
    path.unlink()
    assert names(routes_videos.delete_video(settings, conn, PLACED)) == sidecars
    assert videos(conn)[PLACED]["error_class"] == "owner_deleted"
    conn.close()


def test_an_interrupted_deletion_is_finished_by_a_repeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, conn, _ = place_unmatched(tmp_path)

    def broken(archive_path: Path, video_id: str) -> bool:
        raise OSError("invented failure")

    with monkeypatch.context() as patched:
        patched.setattr(download, "remove_from_archive", broken)
        with pytest.raises(HTTPException) as failed:
            routes_videos.delete_video(settings, conn, PLACED)
    assert failed.value.status_code == 500
    assert deleted_events(conn) == []

    assert routes_videos.delete_video(settings, conn, PLACED)["deleted_files"] == []
    assert videos(conn)[PLACED]["error_class"] == "owner_deleted"
    assert not download.archive_contains(settings.archive_path, PLACED)
    conn.close()


@pytest.mark.parametrize("plex", [True, False])
def test_only_a_finished_deletion_queues_a_plex_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plex: bool
) -> None:
    settings, conn, path = place_unmatched(tmp_path)
    if plex:
        settings = with_plex(settings)

    def jobs() -> list[object]:
        rows = conn.execute("SELECT payload_json FROM job WHERE type = 'plex_refresh'").fetchall()
        return [json.loads(str(row[0])) for row in rows]

    with monkeypatch.context() as patched:
        refuse_unlink(patched, path)
        with pytest.raises(HTTPException):
            routes_videos.delete_video(settings, conn, PLACED)
    assert jobs() == []
    routes_videos.delete_video(settings, conn, PLACED)
    routes_videos.delete_video(settings, conn, PLACED)
    assert jobs() == ([{"deleted_artist_id": 1}] if plex else [])
    conn.close()


def with_plex(settings: Settings) -> Settings:
    # Set after the download, so placing the file calls no Plex.
    return settings.model_copy(
        update={"plex_url": "http://plex.example.test:32400", "plex_token": "fixture-token"}
    )


def test_the_route_needs_the_key_and_answers_like_the_service(tmp_path: Path) -> None:
    settings, conn, path = place_unmatched(tmp_path)
    seed_video(conn, WAITING, "Waiting", decision=None)
    conn.close()
    with TestClient(create_app(settings)) as client:
        url = f"/api/videos/{PLACED}/delete"
        assert client.post(url).status_code == 401
        assert path.is_file()
        assert client.post("/api/videos/nope/delete", headers=KEY).status_code == 404
        waiting = client.post(f"/api/videos/{WAITING}/delete", headers=KEY)
        assert waiting.status_code == 422
        assert "not_downloaded" in waiting.json()["detail"]
        done = client.post(url, headers=KEY)
        assert done.status_code == 200
        assert set(done.json()) == {
            "video_id",
            "artist_id",
            "artist",
            "title",
            "already_deleted",
            "deleted_files",
            "bytes_freed",
        }
        assert str(tmp_path) not in done.text
        assert not path.exists()
        again = client.post(url, headers=KEY)
        assert (again.status_code, again.json()["already_deleted"]) == (200, True)
        shown = client.get(f"/api/videos/{PLACED}", headers=KEY).json()
        assert shown["error_class"] == "owner_deleted"
