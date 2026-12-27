"""The UI on a narrow screen (VIBARR-19)."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_settings_pages import client_for, open_db, seed_removal, submit
from test_settings_pages import make_settings as removal_settings
from test_ui_review_navigation import V1, _job, _video, make_settings, seed

from vibarr import __version__, db, plex_refresh
from vibarr.api.app import create_app
from vibarr.config import RUNTIME_FIELDS

CSS = Path(__file__).parents[1] / "vibarr" / "ui" / "static" / "vibarr.css"
SIGNALS = {
    "version": 2,
    "source_match": {"matched": True, "via": "imvdb", "points": 40},
    "channel_role": {"role": "official", "points": 20},
    "official_marker": {"matched": "official music video", "points": 10},
    "duration": {"track_s": 214, "video_s": 212, "delta_s": 2, "band": 5, "points": 10},
    "release_year": {"album_year": 2010, "published_year": 2010, "points": 5},
    "views": {"video_views": 120000, "artist_median": 90000, "points": 5},
    "keywords": {"hits": ["live"], "points": -20},
    "hard_rejects": [],
}


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    settings = make_settings(tmp_path)
    db.migrate(settings.db_path)
    connection = db.connect(settings.db_path)
    seed(connection)
    connection.close()
    with TestClient(create_app(settings), headers={"Origin": "http://testserver"}) as test_client:
        yield test_client


@pytest.fixture
def conn(client: TestClient) -> Iterator[sqlite3.Connection]:
    connection = db.connect(client.app.state.settings.db_path)
    yield connection
    connection.close()


def _assert_tables_scroll(page: str) -> None:
    """Every wide table on the page opens directly inside a focusable scroll box."""
    tables = list(re.finditer(r'<table class="(?:videos|jobs|grid)\b[^"]*">', page))
    assert tables, "no table rendered"
    for table in tables:
        before = page[: table.start()].rstrip()
        assert re.search(
            r'<div class="table-scroll" role="region" aria-label="[^"]+" tabindex="0">$', before
        ), before[-200:]


def test_wide_tables_scroll_in_their_own_container(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    _video(conn, "bbbbbbbbbb1", 1, "Artist One - Broken Song", 200, None, status="failed")
    conn.execute("UPDATE video SET decision = 'approved' WHERE video_id = ?", (V1,))
    _job(conn, 11, f'{{"video_id": "{V1}"}}')
    for url in (
        "/ui/videos",
        "/ui/jobs",
        "/ui/problems",
        "/ui/dryrun",
        "/ui/library/1",
        "/ui/review/approve-all",
    ):
        _assert_tables_scroll(client.get(url).text)
    settings_html = client.get("/ui/settings").text
    assert settings_html.count('data-label="Default"') == len(RUNTIME_FIELDS)
    assert settings_html.count('data-label="Takes effect"') == len(RUNTIME_FIELDS)
    plex_refresh.record_event(
        conn, plex_refresh.ArtistRefresh(artist_id=1, artist_name="Artist One", error="boom")
    )
    conn.commit()
    failures = client.get("/ui/settings").text.split("<h3>Recent failures</h3>")[1]
    _assert_tables_scroll(failures)


def test_the_settings_confirmation_table_scrolls(tmp_path: Path) -> None:
    settings = removal_settings(tmp_path)
    conn = open_db(settings)
    seed_removal(conn, settings)
    with client_for(settings) as client:
        assert submit(client, {"duration_tolerance_s": "30"}).status_code == 303
        confirm = submit(client, {"duration_tolerance_s": "10"})
    conn.close()
    assert "Confirm: this can delete files" in confirm.text
    _assert_tables_scroll(confirm.text)


def test_the_stylesheet_url_carries_the_version(client: TestClient) -> None:
    url = f"/ui/static/vibarr.css?v={__version__}"
    for page in ("/ui/library", "/ui/settings"):
        assert f'href="{url}"' in client.get(page).text
    assert client.get(url).status_code == 200


def test_pages_leave_pinch_zoom_on(client: TestClient) -> None:
    for url in ("/ui/review", "/ui/settings"):
        page = client.get(url).text
        assert "maximum-scale" not in page and "user-scalable" not in page


def test_narrow_rules_do_not_reach_the_desktop() -> None:
    css = CSS.read_text(encoding="utf-8")
    queries = re.findall(r"@media([^{]*)\{", css)
    assert queries
    for query in queries:
        width = re.fullmatch(r"\s*\(max-width: (\d+)px\)\s*", query)
        assert width is not None, query
        assert int(width.group(1)) <= 1199
    assert "min-height: 44px" in css
    assert "font-size: 16px" in css


def test_the_score_breakdown_can_be_folded(client: TestClient, conn: sqlite3.Connection) -> None:
    conn.execute("UPDATE video SET signals_json = ? WHERE video_id = ?", (json.dumps(SIGNALS), V1))
    conn.commit()
    page = client.get("/ui/review").text
    assert re.search(
        r'<details class="signals-box" open>\s*<summary>Score breakdown</summary>\s*'
        r'<table class="signals">',
        page,
    )


def _luminance(colour: str, brightness: float) -> float:
    total = 0.0
    for start, weight in ((1, 0.2126), (3, 0.7152), (5, 0.0722)):
        channel = min(int(colour[start : start + 2], 16) * brightness / 255, 1.0)
        linear = channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4
        total += weight * linear
    return total


def test_primary_buttons_have_a_readable_label() -> None:
    css = CSS.read_text(encoding="utf-8")
    rule = re.search(
        r"^button\.primary \{ background: var\((--[\w-]+)\); color: (#[0-9a-f]{6}); \}$", css, re.M
    )
    assert rule is not None
    fill = re.search(rf"^  {rule.group(1)}: (#[0-9a-f]{{6}});$", css, re.M)
    assert fill is not None
    assert "button:hover { filter: brightness(1.1); }" in css
    for brightness in (1.0, 1.1):
        light = _luminance(fill.group(1), brightness)
        dark = _luminance(rule.group(2), brightness)
        assert (light + 0.05) / (dark + 0.05) >= 4.5
    assert "button:disabled { opacity: 0.5;" in css


def test_stacked_rows_name_every_value(client: TestClient, conn: sqlite3.Connection) -> None:
    _video(conn, "bbbbbbbbbb1", 1, "Artist One - Broken Song", 200, None, status="failed")
    _video(conn, "bbbbbbbbbb2", 1, "Artist One - Ignored Song", 200, None, status="ignored")
    conn.execute("UPDATE video SET decision = 'approved' WHERE video_id = ?", (V1,))
    _job(conn, 11, f'{{"video_id": "{V1}"}}')
    for url in (
        "/ui/videos",
        "/ui/jobs",
        "/ui/problems",
        "/ui/problems?view=ignored",
        "/ui/dryrun",
        "/ui/library/1",
    ):
        table = re.search(r'<table class="[^"]* stack">(.*?)</table>', client.get(url).text, re.S)
        assert table is not None, url
        head, body = table.group(1).split("</thead>")
        names = re.findall(r"<th(?: [^>]*)?>(.*?)</th>", head)
        rows = body.split("<tr")[1:]
        assert names and rows, url
        for row in rows:
            labels = [
                "".join(re.findall(r'data-label="([^"]*)"', cell))
                for cell in re.findall(r"<td([^>]*)>", row)
            ]
            assert labels == names, url


def test_rows_stack_only_on_phones() -> None:
    before, phone = CSS.read_text(encoding="utf-8").split("@media (max-width: 600px) {")
    assert "table.stack" not in before
    assert "table.videos, table.jobs { min-width: 48rem; }" in before
    assert "table.stack { display: block; min-width: 0;" in phone
    assert "@media" not in phone


def test_reject_controls_have_a_readable_label() -> None:
    css = CSS.read_text(encoding="utf-8")
    colours = dict(re.findall(r"^  (--[\w-]+): (#[0-9a-f]{6});$", css, re.M))
    outline = "background: transparent; border: 1px solid var(--danger); color: var(--danger);"
    assert f"button.reject {{ {outline} }}" in css
    assert "a.button.reject, a.button.reject:hover { border-color: var(--danger);" in css
    label = _luminance(colours["--danger"], 1.0)
    for ground in ("--bg", "--panel"):
        assert (label + 0.05) / (_luminance(colours[ground], 1.0) + 0.05) >= 4.5


def test_reject_stays_clear_of_approve_on_a_phone() -> None:
    css = CSS.read_text(encoding="utf-8")
    phone = css.split("@media (max-width: 600px) {")[1]
    assert ".bulk-bar .reject { margin: 1rem 0 0; }" in phone
    assert ".bulk-all { display: flex; flex-wrap: wrap; gap: 1.5rem; }" in css
