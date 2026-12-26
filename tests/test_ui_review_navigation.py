"""Review filters, "Approve all" and the links between the UI pages (VIBARR-18 M1)."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from html import unescape
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from vibarr import db, download, plex_refresh
from vibarr.api import routes_videos
from vibarr.api.app import create_app
from vibarr.config import Settings, load_settings
from vibarr.ui import routes as ui_routes

NOW = "2026-12-10T00:00:00Z"
V1, V2, V3, V4, V5, V6, V7 = (f"aaaaaaaaaa{n}" for n in range(1, 8))


def make_settings(tmp_path: Path, **overrides: str) -> Settings:
    environ = {
        "VIBARR_DB_PATH": str(tmp_path / "config" / "vibarr.db"),
        "VIBARR_MUSIC_DIR": str(tmp_path / "music"),
        "VIBARR_MUSICVIDEOS_DIR": str(tmp_path / "musicvideos"),
        "VIBARR_API_KEY": "test-api-key",
        **overrides,
    }
    return load_settings(environ)


def _video(
    conn: sqlite3.Connection,
    video_id: str,
    artist_id: int,
    title: str,
    duration: int | None,
    content_class: str | None,
    *,
    status: str = "discovered",
    decision: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO video (video_id, artist_id, content_type, title, song_title, duration_s, "
        "status, score, decision, content_class, created_at, updated_at) "
        "VALUES (?, ?, 'music_video', ?, ?, ?, ?, 70, ?, ?, ?, ?)",
        (video_id, artist_id, title, title, duration, status, decision, content_class, NOW, NOW),
    )


def seed(conn: sqlite3.Connection) -> None:
    for artist_id, name in ((1, "Artist One"), (2, "Artist Two")):
        conn.execute(
            "INSERT INTO artist (id, name, enabled, has_track_files, created_at, updated_at) "
            "VALUES (?, ?, 1, 1, ?, ?)",
            (artist_id, name, NOW, NOW),
        )
    for track_id, artist_id, title, seconds, album in (
        (101, 1, "Song One", 214, "Album One"),
        (102, 1, "Song Two", 198, "Album One"),
        (201, 2, "Other Song", 214, "Album Two"),
    ):
        conn.execute(
            "INSERT INTO track_ref (id, artist_id, title, album_title, duration_ms, filename, "
            "path, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                track_id,
                artist_id,
                title,
                album,
                seconds * 1000,
                f"{title}.flac",
                f"/music/{title}.flac",
                NOW,
                NOW,
            ),
        )
    pending = (
        (V1, 1, "Artist One - Song One (Official Music Video)", 212, "official_music_video"),
        (V2, 1, "Artist One - Song Two (Official Lyric Video)", 198, "official_lyric"),
        (V3, 1, "Artist One - Unlisted Song", 200, "official_lyric"),
        (V4, 1, "Artist One - Song One (Official Audio)", None, "official_audio"),
        (V5, 2, "Artist Two - Other Song", 214, "official_music_video"),
    )
    for video_id, artist_id, title, duration, content_class in pending:
        _video(conn, video_id, artist_id, title, duration, content_class)
        conn.execute(
            "INSERT INTO candidate (artist_id, video_id, source, title, duration_s, score, "
            "status, signals_json, created_at, updated_at) "
            "VALUES (?, ?, 'channel_enum', ?, ?, 70, 'pending', '{}', ?, ?)",
            (artist_id, video_id, title, duration, NOW, NOW),
        )
    _video(
        conn,
        V6,
        1,
        "Artist One - Placed Song",
        214,
        None,
        status="downloaded",
        decision="auto",
    )
    conn.execute(
        "UPDATE video SET path = '/videos/placed.mp4', album = 'R&B #1', track_ref_id = 101 "
        "WHERE video_id = ?",
        (V6,),
    )
    _video(
        conn,
        V7,
        1,
        "Artist One - Refused Song",
        214,
        None,
        status="rejected",
        decision="rejected",
    )
    conn.commit()


def _client(settings: Settings) -> TestClient:
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    seed(conn)
    conn.close()
    return TestClient(create_app(settings), headers={"Origin": "http://testserver"})


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    with _client(make_settings(tmp_path)) as test_client:
        yield test_client


@pytest.fixture
def conn(client: TestClient) -> Iterator[sqlite3.Connection]:
    connection = db.connect(client.app.state.settings.db_path)
    yield connection
    connection.close()


def _shown(text: str) -> list[str]:
    """The videos listed on a page, by their row or card anchor, in page order."""
    return re.findall(r'id="video-(aaaaaaaaaa\d)"', text)


def _decision(conn: sqlite3.Connection, video_id: str) -> str | None:
    row = conn.execute("SELECT decision FROM video WHERE video_id = ?", (video_id,)).fetchone()
    return None if row["decision"] is None else str(row["decision"])


def _href(text: str, rel: str) -> str:
    found = re.search(rf'href="([^"]*)" rel="{rel}"', text)
    assert found is not None, f"no {rel} link"
    return unescape(found.group(1))


# --- review: artist filter and paging -------------------------------------------------------


def test_review_filters_by_artist(client: TestClient) -> None:
    page = client.get("/ui/review", params={"artist_id": "2"})
    assert page.status_code == 200
    assert _shown(page.text) == [V5]
    assert "(1 pending)" in page.text


def test_review_artist_filter_combines_with_the_class_filter(client: TestClient) -> None:
    page = client.get("/ui/review", params={"artist_id": "1", "class": "official_lyric"})
    assert sorted(_shown(page.text)) == [V2, V3]
    assert re.search(r'value="official_lyric"\s+selected', page.text)
    assert re.search(r'<option value="1"\s+selected', page.text)


def test_review_filters_survive_pagination(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ui_routes, "REVIEW_PAGE_SIZE", 1)
    first = client.get("/ui/review", params={"artist_id": "1", "class": "official_lyric"}).text
    link = _href(first, "next")
    assert "class=official_lyric" in link
    assert "artist_id=1" in link
    assert "page=2" in link
    second = client.get(link).text
    assert sorted(_shown(first) + _shown(second)) == [V2, V3]
    assert "page=" not in _href(second, "prev")


def test_review_actions_return_to_the_same_filter_and_page(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ui_routes, "REVIEW_PAGE_SIZE", 1)
    fields = {"class": "official_lyric", "artist_id": "1", "page": "2"}
    page = client.get("/ui/review", params=fields).text
    for name, value in fields.items():
        assert f'name="{name}" value="{value}"' in page
    expected = "/ui/review?class=official_lyric&artist_id=1&page=2"
    for action, video_id in (("approve", V2), ("reject", V3)):
        done = client.post(f"/ui/review/{video_id}/{action}", data=fields, follow_redirects=False)
        assert done.status_code == 303
        assert done.headers["location"] == expected
    plain = client.post(f"/ui/review/{V1}/approve", follow_redirects=False)
    assert plain.headers["location"] == "/ui/review"
    past_the_end = client.get("/ui/review", params={"page": "99"}).text
    assert "page 2 of 2" in past_the_end
    assert len(_shown(past_the_end)) == 1


def test_review_accepts_an_empty_artist_and_refuses_a_bad_one(client: TestClient) -> None:
    everything = client.get("/ui/review", params={"artist_id": ""})
    assert everything.status_code == 200
    assert sorted(_shown(everything.text)) == [V1, V2, V3, V4, V5]
    assert client.get("/ui/review", params={"artist_id": "abc"}).status_code == 422


# --- approve all: the service ---------------------------------------------------------------


def _ids(rows: tuple[sqlite3.Row, ...]) -> list[str]:
    return sorted(str(row["video_id"]) for row in rows)


def _reasons(skipped: tuple[routes_videos.SkippedVideo, ...]) -> dict[str, str]:
    return {item.video_id: item.reason for item in skipped}


def _dump(conn: sqlite3.Connection) -> dict[str, list[tuple[object, ...]]]:
    return {
        table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
        for table in ("video", "candidate", "event", "job")
    }


def test_bulk_plan_splits_ready_and_skipped_and_writes_nothing(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    before = _dump(conn)
    plan = routes_videos.plan_bulk_approval(client.app.state.settings, conn)
    assert _ids(plan.ready) == [V1, V2, V5]
    assert _reasons(plan.skipped) == {V3: "no_track_match", V4: "track_match_unknown"}
    assert plan.matched == 5
    assert _dump(conn) == before


def _outcome(conn: sqlite3.Connection, video_id: str) -> tuple[object, ...]:
    video = conn.execute(
        "SELECT status, decision FROM video WHERE video_id = ?", (video_id,)
    ).fetchone()
    candidate = conn.execute(
        "SELECT status, decided_by FROM candidate WHERE video_id = ?", (video_id,)
    ).fetchone()
    event = conn.execute(
        "SELECT kind, artist_id, payload_json FROM event WHERE video_id = ?", (video_id,)
    ).fetchone()
    return (*video, *candidate, *event)


def test_bulk_approval_equals_single_approve(tmp_path: Path) -> None:
    outcomes = []
    for bulk in (False, True):
        settings = make_settings(tmp_path / str(bulk))
        db.migrate(settings.db_path)
        connection = db.connect(settings.db_path)
        seed(connection)
        if bulk:
            plan = routes_videos.plan_bulk_approval(settings, connection)
            result = routes_videos.approve_pending(settings, connection, token=plan.token)
            assert result is not None
            assert result.approved == 3
        else:
            routes_videos.approve_video(connection, V1)
        outcomes.append(_outcome(connection, V1))
        connection.close()
    assert outcomes[0] == outcomes[1]
    assert outcomes[0][:4] == ("discovered", "approved", "approved", "user")


def test_bulk_approval_with_the_rule_off_or_a_relink_skips_nothing(
    client: TestClient, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    rule_off = make_settings(tmp_path, VIBARR_REQUIRE_TRACK_MATCH="false")
    plan = routes_videos.plan_bulk_approval(rule_off, conn)
    assert len(plan.ready) == 5
    assert plan.skipped == ()
    settings = client.app.state.settings
    routes_videos.relink_video(conn, V3, 101, settings=settings)
    assert V3 in _ids(routes_videos.plan_bulk_approval(settings, conn).ready)


def test_a_changed_set_approves_nothing(client: TestClient, conn: sqlite3.Connection) -> None:
    settings = client.app.state.settings
    plan = routes_videos.plan_bulk_approval(settings, conn)
    routes_videos.reject_video(conn, V1)
    assert routes_videos.approve_pending(settings, conn, token=plan.token) is None
    count = conn.execute("SELECT COUNT(*) FROM video WHERE decision = 'approved'").fetchone()
    assert count[0] == 0


def test_a_video_decided_during_the_run_is_skipped_not_overwritten(
    client: TestClient, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = client.app.state.settings
    stale = routes_videos.plan_bulk_approval(settings, conn)
    routes_videos.reject_video(conn, V1)
    monkeypatch.setattr(routes_videos, "plan_bulk_approval", lambda *args, **kwargs: stale)
    result = routes_videos.approve_pending(settings, conn, token=stale.token)
    assert result is not None
    assert result.approved == 2
    assert _reasons(result.skipped)[V1] == "not_pending"
    assert _decision(conn, V1) == "rejected"


# --- approve all: the pages -----------------------------------------------------------------


def _token(text: str) -> str:
    found = re.search(r'name="token" value="([0-9a-f]{64})"', text)
    assert found is not None
    return found.group(1)


def test_approve_all_confirms_the_count_before_changing_anything(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    assert 'href="/ui/review/approve-all"' in client.get("/ui/review").text
    before = _dump(conn)
    page = client.get("/ui/review/approve-all")
    assert page.status_code == 200
    assert "5 video(s) match" in page.text
    assert "3 will be approved and 2 skipped" in page.text
    assert "Approve 3 video(s)</button>" in page.text
    assert _dump(conn) == before


def test_approve_all_covers_every_page_of_the_filter_only(
    client: TestClient, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ui_routes, "REVIEW_PAGE_SIZE", 1)
    token = _token(client.get("/ui/review/approve-all", params={"artist_id": "1"}).text)
    done = client.post("/ui/review/approve-all", data={"artist_id": "1", "token": token})
    assert done.status_code == 200
    assert "Approved 2 video(s)" in done.text
    assert [_decision(conn, video_id) for video_id in (V1, V2, V5)] == [
        "approved",
        "approved",
        None,
    ]


def test_approve_all_reports_skipped_videos_with_the_reason(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    fields = {"token": _token(client.get("/ui/review/approve-all").text)}
    report = client.post("/ui/review/approve-all", data=fields)
    text = unescape(report.text)
    for expected in (
        f"video_id={V3}",
        f"video_id={V4}",
        "no track Lidarr lists for this artist matches the title and duration",
        "the title matches a track, but a duration is missing",
        "Skipped videos stay in the review queue.",
    ):
        assert expected in text
    assert _decision(conn, V3) is None
    assert _decision(conn, V4) is None
    before = _dump(conn)
    again = client.post("/ui/review/approve-all", data=fields, follow_redirects=False)
    assert again.status_code == 303
    assert again.headers["location"] == "/ui/review/approve-all?changed=true"
    assert "Nothing was approved" in client.get(again.headers["location"]).text
    assert _dump(conn) == before


def test_approve_all_respects_the_download_budget_and_bad_filters(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, VIBARR_MAX_DOWNLOADS_PER_HOUR="1")
    with _client(settings) as client:
        conn = db.connect(settings.db_path)
        for bad in ({"class": "bogus"}, {"artist_id": "abc"}):
            assert client.get("/ui/review/approve-all", params=bad).status_code == 422
            assert client.post("/ui/review/approve-all", data=bad).status_code == 422
        assert _decision(conn, V1) is None
        token = _token(client.get("/ui/review/approve-all").text)
        assert client.post("/ui/review/approve-all", data={"token": token}).status_code == 200
        assert conn.execute("SELECT COUNT(*) FROM job").fetchone()[0] == 0
        client.post("/ui/jobs/sweep", data={"artist_id": ""})
        assert conn.execute("SELECT COUNT(*) FROM job").fetchone()[0] == 3
        assert download.download_claim_budget(settings, conn).allowed == 1
        conn.close()


# --- filtered videos and jobs views ---------------------------------------------------------


def test_videos_page_shows_every_status_of_one_artist(client: TestClient) -> None:
    page = client.get("/ui/videos", params={"artist_id": "1"})
    assert page.status_code == 200
    assert sorted(_shown(page.text)) == [V1, V2, V3, V4, V6, V7]
    assert client.get("/ui/videos", params={"artist_id": "99"}).status_code == 404


def test_videos_page_filters_by_video_album_and_track(client: TestClient) -> None:
    for params, expected in (
        ({"video_id": V2}, [V2]),
        ({"album": "R&B #1"}, [V6]),
        ({"album": "Album One"}, [V6]),
        ({"track_id": "101"}, [V6]),
    ):
        assert _shown(client.get("/ui/videos", params=params).text) == expected, params


def test_videos_filter_survives_pagination(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ui_routes, "VIDEOS_PAGE_SIZE", 2)
    url: str | None = "/ui/videos?artist_id=1"
    seen: list[str] = []
    pages = 0
    while url is not None:
        text = client.get(url).text
        seen += _shown(text)
        pages += 1
        url = _href(text, "next") if 'rel="next"' in text else None
        assert url is None or "artist_id=1" in url
    assert pages == 3
    assert sorted(seen) == [V1, V2, V3, V4, V6, V7]


def test_videos_actions_return_to_the_filtered_videos_page(client: TestClient) -> None:
    fields = {"view": "videos", "artist_id": "1"}
    assert 'name="view" value="videos"' in client.get("/ui/videos?artist_id=1").text
    for path, data in (
        (f"/ui/review/{V1}/approve", fields),
        (f"/ui/review/{V2}/reject", fields),
        (f"/ui/videos/{V3}/relink", {**fields, "track_ref_id": "101"}),
    ):
        done = client.post(path, data=data, follow_redirects=False)
        assert done.status_code == 303
        assert done.headers["location"] == "/ui/videos?artist_id=1"


def _job(conn: sqlite3.Connection, job_id: int, payload: str) -> None:
    conn.execute(
        "INSERT INTO job (id, type, state, payload_json, attempts, max_attempts, priority, "
        "created_at, updated_at) VALUES (?, 'download', 'queued', ?, 0, 3, 0, ?, ?)",
        (job_id, payload, NOW, NOW),
    )
    conn.commit()


def _job_rows(text: str) -> list[str]:
    return re.findall(r'id="job-(\d+)"', text)


def test_jobs_page_filters_by_job_and_video(client: TestClient, conn: sqlite3.Connection) -> None:
    _job(conn, 11, f'{{"video_id": "{V1}"}}')
    _job(conn, 12, f'{{"video_id": "{V2}"}}')
    assert _job_rows(client.get("/ui/jobs", params={"job_id": "11"}).text) == ["11"]
    assert _job_rows(client.get("/ui/jobs", params={"video_id": V2}).text) == ["12"]
    _job(conn, 13, "not json")
    filtered = client.get("/ui/jobs", params={"video_id": V1})
    assert filtered.status_code == 200
    assert _job_rows(filtered.text) == ["11"]
    assert client.get("/ui/jobs").status_code == 200


# --- links ----------------------------------------------------------------------------------


def _page(client: TestClient, url: str) -> str:
    response = client.get(url)
    assert response.status_code == 200
    return unescape(response.text)


def _videos_href(**params: object) -> str:
    return 'href="/ui/videos?' + "&".join(f"{k}={v}" for k, v in params.items()) + '"'


def _youtube(video_id: str) -> str:
    return f'href="https://www.youtube.com/watch?v={video_id}"'


def test_artists_page_links_each_artist_to_all_their_videos(client: TestClient) -> None:
    text = _page(client, "/ui/artists")
    for artist_id, name in ((1, "Artist One"), (2, "Artist Two")):
        assert f"{_videos_href(artist_id=artist_id)}>{name}</a>" in text


def test_library_pages_link_artist_video_and_album(client: TestClient) -> None:
    assert 'href="/ui/library/1">Artist One</a>' in _page(client, "/ui/library")
    text = _page(client, "/ui/library/1")
    assert f"{_videos_href(artist_id=1)}>All videos, every status</a>" in text
    assert _videos_href(video_id=V6) in text
    assert _youtube(V6) in text
    assert f"{_videos_href(artist_id=1, album='R%26B%20%231')}>R&B #1</a>" in text


def test_jobs_page_links_job_video_and_artist(client: TestClient, conn: sqlite3.Connection) -> None:
    _job(conn, 11, f'{{"video_id": "{V1}"}}')
    _job(conn, 12, '{"video_id": "zzzzzzzzzzz"}')
    text = _page(client, "/ui/jobs")
    assert 'href="/ui/jobs?job_id=11">11</a>' in text
    assert f"{_videos_href(video_id=V1)}>Artist One - Song One (Official Music Video)</a>" in text
    assert f"{_videos_href(artist_id=1)}>Artist One</a>" in text
    assert _youtube(V1) in text
    assert f"{_videos_href(video_id='zzzzzzzzzzz')}>zzzzzzzzzzz</a>" in text


@pytest.mark.parametrize("view", ["failed", "ignored"])
def test_problems_page_links_video_artist_album_and_jobs(
    client: TestClient, conn: sqlite3.Connection, view: str
) -> None:
    conn.execute("UPDATE video SET status = ?, album = 'Album One' WHERE video_id = ?", (view, V1))
    conn.commit()
    text = _page(client, f"/ui/problems?view={view}")
    assert _videos_href(video_id=V1) in text
    assert _youtube(V1) in text
    assert f"{_videos_href(artist_id=1)}>Artist One</a>" in text
    assert f"{_videos_href(artist_id=1, album='Album%20One')}>Album One</a>" in text
    assert f'href="/ui/jobs?video_id={V1}">jobs</a>' in text


def test_review_page_links_video_artist_album_and_track(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    conn.execute(
        "UPDATE video SET album = 'Album One', track_ref_id = 101 WHERE video_id = ?", (V1,)
    )
    conn.commit()
    text = _page(client, "/ui/review")
    assert _videos_href(video_id=V1) in text
    assert _youtube(V1) in text
    assert f"{_videos_href(artist_id=1)}>Artist One</a>" in text
    assert f"{_videos_href(artist_id=1, album='Album%20One')}>Album One</a>" in text
    assert f"{_videos_href(artist_id=1, track_id=101)}>Song One</a>" in text


def test_videos_and_dryrun_pages_link_video_artist_and_track(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    routes_videos.approve_video(conn, V1)
    routes_videos.relink_video(conn, V1, 101, settings=client.app.state.settings)
    for url in ("/ui/videos", "/ui/dryrun"):
        text = _page(client, url)
        assert _videos_href(video_id=V1) in text, url
        assert f"{_videos_href(artist_id=1)}>Artist One</a>" in text, url
        assert f"{_videos_href(artist_id=1, track_id=101)}>Song One</a>" in text, url


def test_plex_failures_link_the_artist_only_when_known(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    plex_refresh.record_event(
        conn, plex_refresh.ArtistRefresh(artist_id=1, artist_name="Artist One", error="boom")
    )
    plex_refresh.record_section_event(
        conn, plex_refresh.SectionRefresh(section_id=3, scanned=False, error="section boom")
    )
    conn.commit()
    link = f"{_videos_href(artist_id=1)}>Artist One</a>"
    settings_page = _page(client, "/ui/settings")
    # Once in the banner, once in the failures table.
    assert settings_page.count(link) == 2
    assert ">video_section</a>" not in settings_page
    banner = _page(client, "/ui/library")
    assert link in banner
    assert "video_section: section boom" in " ".join(banner.split())
