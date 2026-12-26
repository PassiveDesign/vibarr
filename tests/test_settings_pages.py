"""The settings API and page (VIBARR-18 M2)."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from html import unescape
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_runtime_settings import (
    A,
    B,
    C,
    D,
    E,
    add_video,
    make_settings,
    open_db,
    put_row,
    saved_rows,
    seed_removal,
    share_file,
)

from vibarr import db, plex_refresh, scheduler
from vibarr.api import app as app_module
from vibarr.api.app import create_app
from vibarr.config import RUNTIME_FIELDS, SECRET_FIELD_NAMES, Settings, load_settings
from vibarr.runtime_settings import SPECS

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


# --------------------------------------------------------------------------- the page


def page(client: TestClient, url: str = "/ui/settings") -> str:
    response = client.get(url)
    assert response.status_code == 200
    return unescape(response.text)


def seen(client: TestClient) -> str:
    match = re.search(r'name="seen" value="([0-9a-f]{64})"', page(client))
    assert match is not None
    return match.group(1)


def submit(client: TestClient, fields: dict[str, str]) -> object:
    data = {"seen": seen(client), **fields} if "seen" not in fields else fields
    return client.post("/ui/settings", data=data, follow_redirects=False)


def hidden_fields(html: str) -> dict[str, str]:
    found = re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', html)
    return {name: unescape(value) for name, value in found}


def form_values(html: str) -> dict[str, str]:
    """What a browser would submit for the settings form as rendered."""
    values = hidden_fields(html)
    for name in RUNTIME_FIELDS:
        box = re.search(rf'<input type="\w+" id="{name}" name="{name}" value="([^"]*)"', html)
        if box is not None:
            values[name] = unescape(box.group(1))
        choice = re.search(rf'<select id="{name}".*?value="(\w+)" selected', html, re.DOTALL)
        if choice is not None:
            values[name] = choice.group(1)
    return values


def test_the_page_shows_every_setting_and_its_restart_note(tmp_path: Path) -> None:
    with client_for(make_settings(tmp_path)) as client:
        html = page(client)
    for name in RUNTIME_FIELDS:
        assert f'<label for="{name}">{SPECS[name].label}</label>' in html
        assert f'id="{name}" name="{name}"' in html
    assert html.count("· no restart</td>") == len(RUNTIME_FIELDS)
    assert html.index("Save settings") < html.index('name="score_auto_accept"')


def test_saving_the_form_applies_at_once(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = open_db(settings)
    seed_removal(conn, settings)
    add_video(conn, "review00001", "Waiting One", decision=None)
    conn.execute("UPDATE video SET score = 85 WHERE video_id = 'review00001'")
    conn.execute(
        "INSERT INTO candidate (artist_id, video_id, source, title, score, status, "
        "signals_json, created_at, updated_at) VALUES (1, 'review00001', 'search', "
        "'Waiting One', 85, 'pending', '{}', 'now', 'now')"
    )
    with client_for(settings) as client:
        assert "score score-auto" in page(client, "/ui/review")
        values = form_values(page(client))
        assert set(RUNTIME_FIELDS) <= set(values)
        response = submit(client, {**values, "score_auto_accept": "90", "concurrency": "3"})
        assert response.status_code == 303
        assert "Settings saved." in page(client, response.headers["location"])
        review = page(client, "/ui/review")
        assert "score score-review" in review
        assert "score score-auto" not in review
        assert client.get("/api/queue", headers=KEY).json()["concurrency"] == 3
    assert saved_rows(conn) == {"config.score_auto_accept": 90, "config.concurrency": 3}
    conn.close()


def test_a_locked_setting_is_read_only_on_the_page(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, VIBARR_CONCURRENCY="3")
    conn = open_db(settings)
    put_row(conn, "concurrency", "1")
    with client_for(settings) as client:
        html = page(client)
        response = submit(client, {"concurrency": "1"})
    assert 'name="concurrency"' not in html
    assert "Set by VIBARR_CONCURRENCY. Change it there and restart Vibarr." in html
    assert "Saved here but not used: 1." in html
    assert response.status_code == 422
    conn.close()


def test_an_invalid_form_keeps_the_input_and_saves_nothing(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = open_db(settings)
    with client_for(settings) as client:
        response = submit(client, {"max_height": "720", "score_w_views": "many"})
    html = unescape(response.text)
    assert response.status_code == 422
    assert 'value="many"' in html
    assert "must be an integer, got 'many'" in html
    assert "Nothing was saved. Check the marked settings." in html
    assert "<details open>" in html
    assert saved_rows(conn) == {}
    conn.close()


def test_the_page_shows_no_path_secret_or_port(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, **SECRETS)
    conn = open_db(settings)
    put_row(conn, "require_track_match", "false")
    seed_removal(conn, settings)
    failure = '{"artist": "Artist One", "path": "/plex/secret-dir", "error": "scan failed"}'
    conn.execute(
        "INSERT INTO event (ts, kind, artist_id, payload_json) VALUES ('now', ?, 1, ?)",
        (plex_refresh.EVENT_KIND, failure),
    )
    with client_for(settings) as client:
        client.auth = ("vibarr", SECRETS["VIBARR_UI_PASSWORD"])
        settings_html = page(client)
        confirm_html = unescape(submit(client, {"require_track_match": "true"}).text)
    assert "scan failed" in settings_html
    assert "Confirm: this can delete files" in confirm_html
    hidden = [*SECRETS.values(), "test-api-key", str(tmp_path), "/plex/secret-dir"]
    if settings.ytdlp_resolved is not None:
        hidden.append(str(settings.ytdlp_resolved))
    for html in (settings_html, confirm_html):
        for value in hidden:
            assert value not in html
    conn.close()


def test_enabling_the_rule_shows_the_list_first(tmp_path: Path) -> None:
    settings, conn = rule_off_library(tmp_path)
    with client_for(settings) as client:
        response = submit(client, {"require_track_match": "true"})
    html = unescape(response.text)
    assert response.status_code == 200
    assert "1 downloaded video(s) will be deleted" in html
    assert "1 video(s) without a file will be rejected." in html
    assert "Require track match: false → true" in html
    assert "Stray Bee" in html
    assert "Artist One/b.mp4" in html
    for video_id in (A, C, E):
        assert video_id not in html
    assert saved_rows(conn) == {"config.require_track_match": False}
    conn.close()


def test_confirming_enables_the_rule_and_deletes_nothing_itself(tmp_path: Path) -> None:
    settings, conn = rule_off_library(tmp_path)
    files = media_files(settings)
    with client_for(settings) as client:
        first = submit(client, {"require_track_match": "true"})
        done = client.post("/ui/settings", data=hidden_fields(first.text), follow_redirects=False)
    assert done.status_code == 303
    assert saved_rows(conn) == {"config.require_track_match": True}
    assert media_files(settings) == files
    conn.close()


def test_a_changed_list_asks_again(tmp_path: Path) -> None:
    settings, conn = rule_off_library(tmp_path)
    with client_for(settings) as client:
        first = submit(client, {"require_track_match": "true"})
        add_video(conn, "later000001", "Late Stray", path=share_file(settings, "late"))
        again = client.post("/ui/settings", data=hidden_fields(first.text), follow_redirects=False)
    html = unescape(again.text)
    assert again.status_code == 200
    assert "The list changed since you confirmed. Nothing was saved; check it again." in html
    assert "2 downloaded video(s)" in html
    assert saved_rows(conn) == {"config.require_track_match": False}
    conn.close()


def test_a_lower_tolerance_with_the_rule_on_asks_first(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = open_db(settings)
    seed_removal(conn, settings)
    with client_for(settings) as client:
        assert submit(client, {"duration_tolerance_s": "30"}).status_code == 303
        lower = submit(client, {"duration_tolerance_s": "10"})
        assert lower.status_code == 200
        for name in ("Stray Bee", "Artist One/e.mp4"):
            assert name in lower.text
        assert saved_rows(conn) == {"config.duration_tolerance_s": 30}

        off = submit(client, {"require_track_match": "false"})
        assert off.status_code == 303
        assert submit(client, {"duration_tolerance_s": "10"}).status_code == 303

        reset = submit(client, {"reset": "require_track_match"})
        assert reset.status_code == 200
        assert "Confirm: this can delete files" in reset.text
        assert hidden_fields(reset.text)["reset"] == "require_track_match"
        done = client.post("/ui/settings", data=hidden_fields(reset.text), follow_redirects=False)
        assert done.status_code == 303
    assert saved_rows(conn) == {"config.duration_tolerance_s": 10}
    conn.close()


def test_a_stale_page_saves_nothing(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    conn = open_db(settings)
    with client_for(settings) as client:
        old = seen(client)
        assert patch(client, {"max_height": 720}).status_code == 200
        response = submit(client, {"seen": old, "max_height": "480"})
        assert response.status_code == 409
        assert "The settings changed since you opened this page." in response.text
        missing = client.post("/ui/settings", data={"max_height": "480"})
        assert missing.status_code == 409
    assert saved_rows(conn) == {"config.max_height": 720}
    assert db.read_setting(conn, "config.max_height") == 720
    conn.close()
