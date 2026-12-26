"""The settings API and page (VIBARR-18 M2)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_runtime_settings import B, D, make_settings, open_db, put_row, seed_removal

from vibarr import scheduler
from vibarr.api import app as app_module
from vibarr.api.app import create_app
from vibarr.config import RUNTIME_FIELDS, SECRET_FIELD_NAMES, Settings, load_settings

KEY = {"X-Api-Key": "test-api-key"}


@contextmanager
def client_for(settings: Settings, *, enable_background: bool = False) -> Iterator[TestClient]:
    open_db(settings).close()
    app = create_app(settings, enable_background=enable_background)
    with TestClient(app, headers={"Origin": "http://testserver"}) as client:
        yield client


def rule_off_library(tmp_path: Path) -> tuple[Settings, sqlite3.Connection]:
    """The removal seed with the rule saved as off."""
    settings = make_settings(tmp_path)
    conn = open_db(settings)
    put_row(conn, "require_track_match", "false")
    seed_removal(conn, settings)
    return settings, conn


def media_files(settings: Settings) -> list[Path]:
    return sorted(path for path in settings.musicvideos_dir.rglob("*") if path.is_file())


def entries(client: TestClient) -> dict[str, dict[str, object]]:
    body = client.get("/api/settings", headers=KEY).json()
    return {entry["name"]: entry for entry in body["settings"]}


def patch(client: TestClient, values: dict[str, object], confirm: str | None = None) -> object:
    body: dict[str, object] = {"values": values}
    if confirm is not None:
        body["confirm"] = confirm
    return client.patch("/api/settings", json=body, headers=KEY)


# --------------------------------------------------------------------------- API


def test_get_settings_describes_every_setting(tmp_path: Path) -> None:
    with client_for(make_settings(tmp_path)) as client:
        body = client.get("/api/settings", headers=KEY).json()
        assert client.get("/api/settings").status_code == 401
        assert client.patch("/api/settings", json={"values": {}}).status_code == 401
    assert len(body["settings"]) == 24
    assert body["ignored"] == []
    for entry in body["settings"]:
        assert entry["restart_required"] is False
        assert entry["applies"]
        assert entry["source"] == "default"


SECRETS = {
    "VIBARR_UI_PASSWORD": "hunter2-ui",
    "VIBARR_LIDARR_API_KEY": "hunter2-lidarr",
    "VIBARR_PLEX_TOKEN": "hunter2-plex",
    "VIBARR_IMVDB_KEY": "hunter2-imvdb",
    "VIBARR_PORT": "58123",
}


def test_the_api_shows_no_secret_path_or_port(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, **SECRETS)
    conn = open_db(settings)
    put_row(conn, "require_track_match", "false")
    seed_removal(conn, settings)
    conn.close()
    with client_for(settings) as client:
        got = client.get("/api/settings", headers=KEY)
        refused = patch(client, {"port": 1, "concurrency": 9})
        confirm = patch(client, {"require_track_match": True})
    assert (got.status_code, refused.status_code, confirm.status_code) == (200, 422, 409)

    names = [entry["name"] for entry in got.json()["settings"]]
    assert names == list(RUNTIME_FIELDS)
    hidden = {*SECRET_FIELD_NAMES, "port", "puid", "pgid", "plex_section_id", "ytdlp_bin"}
    hidden |= {
        name
        for name in Settings.model_fields
        if name.endswith(("_dir", "_path", "_url", "_file", "_csv", "_id"))
    }
    assert not hidden & set(names)
    secrets = [*SECRETS.values(), "test-api-key", str(tmp_path)]
    for response in (got, refused, confirm):
        for secret in secrets:
            assert secret not in response.text


def test_a_locked_setting_is_refused_by_the_api(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, VIBARR_CONCURRENCY="3")
    with client_for(settings) as client:
        entry = entries(client)["concurrency"]
        response = patch(client, {"concurrency": 1})
    assert (entry["editable"], entry["source"], entry["value"]) == (False, "environment", 3)
    assert response.status_code == 422
    assert "VIBARR_CONCURRENCY" in response.json()["detail"]["errors"]["concurrency"]


def test_patch_validates_like_the_environment(tmp_path: Path) -> None:
    bad = {
        "concurrency": "9",
        "probe_titles": "maybe",
        "sweep_cron": "daily",
        "quiet_hours": "25:00",
        "max_height": "tall",
    }
    expected = {}
    for name, raw in bad.items():
        with pytest.raises(ValueError) as excinfo:
            load_settings({f"VIBARR_{name.upper()}": raw})
        expected[name] = str(excinfo.value).split(f"VIBARR_{name.upper()}: ", 1)[1]
    with client_for(make_settings(tmp_path)) as client:
        response = patch(client, dict(bad))
        assert response.status_code == 422
        assert response.json()["detail"] == {"message": "nothing was saved", "errors": expected}
        assert patch(client, {"concurrency": True}).status_code == 422
        assert patch(client, {"concurrency": [1]}).status_code == 422

        saved = patch(client, {"concurrency": 3})
        assert saved.status_code == 200
        assert saved.json()["changed"] == {"concurrency": {"old": 2, "new": 3}}
        assert patch(client, {"concurrency": None}).status_code == 200
        entry = entries(client)["concurrency"]
    assert (entry["value"], entry["source"]) == (2, "default")


def test_enabling_the_rule_by_api_needs_the_token(tmp_path: Path) -> None:
    settings, conn = rule_off_library(tmp_path)
    files = media_files(settings)
    with client_for(settings) as client:
        first = patch(client, {"require_track_match": True})
        assert first.status_code == 409
        detail = first.json()["detail"]
        assert [item["video_id"] for item in detail["removal"]["deletes"]] == [B]
        assert [item["video_id"] for item in detail["removal"]["rejects"]] == [D]
        assert entries(client)["require_track_match"]["value"] is False

        assert patch(client, {"require_track_match": True}, "wrong").status_code == 409
        done = patch(client, {"require_track_match": True}, detail["confirm"])
        assert done.status_code == 200
        assert entries(client)["require_track_match"]["value"] is True
    event = conn.execute("SELECT * FROM event WHERE kind = 'settings_changed'").fetchone()
    assert '"files_to_delete": 1' in str(event["payload_json"])
    assert media_files(settings) == files
    conn.close()


def test_a_changed_cron_moves_the_sweep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[scheduler.NightlySweepScheduler] = []

    class Recording(scheduler.NightlySweepScheduler):
        def __init__(self, settings: Settings) -> None:
            super().__init__(settings)
            made.append(self)

    monkeypatch.setattr(app_module, "NightlySweepScheduler", Recording)

    def next_run() -> tuple[int, int]:
        assert made[0]._scheduler is not None
        run = made[0]._scheduler.get_job(scheduler.SWEEP_JOB_ID).next_run_time
        return run.hour, run.minute

    with client_for(make_settings(tmp_path), enable_background=True) as client:
        assert next_run() == (3, 30)
        assert patch(client, {"sweep_cron": "15 4 * * *"}).status_code == 200
        assert next_run() == (4, 15)
