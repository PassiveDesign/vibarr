"""``/metrics``: real counters from the database, in valid Prometheus exposition format."""

from __future__ import annotations

import re
import sqlite3

import pytest
from fastapi.testclient import TestClient
from m3_fixtures import connect, seed_library

from vibarr import db
from vibarr.api import metrics
from vibarr.api.app import create_app
from vibarr.config import Settings

TEST_API_KEY = "test-api-key"
_LINE_RE = re.compile(
    r"^[a-zA-Z_:][a-zA-Z0-9_:]*(\{[a-z_]+=\"[^\"]*\"(,[a-z_]+=\"[^\"]*\")*\})? -?\d+(\.\d+)?$"
)


@pytest.fixture
def populated(settings: Settings) -> sqlite3.Connection:
    """A migrated database with one artist, one video, one candidate and three jobs."""
    db.migrate(settings.db_path)
    conn = connect(settings)
    seed_library(conn, settings)
    conn.execute(
        "INSERT INTO candidate (artist_id, video_id, title, source, score, signals_json, status, "
        "created_at, updated_at) VALUES (1, 'aaaaaaaaaa1', 'Song One', 'ytmusic_omv', 95, "
        "'{}', 'auto', '2026-12-10T00:00:00Z', '2026-12-10T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO job (type, payload_json, state, attempts, max_attempts, priority, "
        "created_at, updated_at) VALUES ('download', '{}', 'queued', 0, 3, 0, "
        "'2026-12-10T00:00:00Z', '2026-12-10T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO job (type, payload_json, state, attempts, max_attempts, priority, "
        "created_at, updated_at) VALUES ('download', '{}', 'done', 1, 3, 0, "
        "'2026-12-10T01:00:00Z', '2026-12-10T01:30:00Z')"
    )
    conn.execute(
        "INSERT INTO video (video_id, artist_id, content_type, title, status, error_class, "
        "created_at, updated_at) VALUES ('aaaaaaaaaa9', 1, 'music_video', 'Gone', 'failed', "
        "'geo_blocked', '2026-12-10T00:00:00Z', '2026-12-10T00:00:00Z')"
    )
    conn.commit()
    return conn


def test_metrics_reports_real_counters(settings: Settings, populated: sqlite3.Connection) -> None:
    with TestClient(create_app(settings)) as client:
        response = client.get("/metrics", headers={"X-Api-Key": TEST_API_KEY})
    assert response.status_code == 200
    body = response.text

    assert "vibarr_up 1" in body
    assert "vibarr_artists_total 1" in body
    assert 'vibarr_videos_total{status="discovered"} 1' in body
    assert 'vibarr_videos_total{status="failed"} 1' in body
    assert 'vibarr_videos_total{status="downloaded"} 0' in body
    assert 'vibarr_candidates_total{status="auto"} 1' in body
    assert 'vibarr_download_failures_total{error_class="geo_blocked"} 1' in body
    assert 'vibarr_download_failures_total{error_class="bot_check"} 0' in body
    assert "vibarr_queue_depth 1" in body
    assert 'vibarr_jobs_total{state="done"} 1' in body
    assert 'vibarr_jobs_total{state="queued"} 1' in body
    assert "vibarr_last_successful_sweep_timestamp_seconds 0" not in body
    assert 'status="downloaded"' in body
    populated.close()


def test_every_line_is_valid_exposition(settings: Settings, populated: sqlite3.Connection) -> None:
    body = metrics.render(populated)
    populated.close()
    for line in body.splitlines():
        if not line or line.startswith("#"):
            continue
        assert _LINE_RE.match(line), line
        assert '"' not in line.split("{", 1)[0]


def test_empty_database_still_exports_zero_series(settings: Settings) -> None:
    db.migrate(settings.db_path)
    conn = connect(settings)
    body = metrics.render(conn)
    conn.close()
    assert "vibarr_artists_total 0" in body
    assert 'vibarr_videos_total{status="rejected"} 0' in body
    assert "vibarr_last_successful_sweep_timestamp_seconds 0" in body


def test_no_telemetry_leaves_the_host(settings: Settings, populated: sqlite3.Connection) -> None:
    """The exposition names only statuses and error classes — never an artist or a path."""
    body = metrics.render(populated)
    populated.close()
    assert "Artist One" not in body
    assert str(settings.music_dir) not in body
    assert "http" not in body


def test_metrics_report_the_ignored_status(settings: Settings) -> None:
    db.migrate(settings.db_path)
    conn = connect(settings)
    seed_library(conn, settings)
    conn.execute("UPDATE video SET status = 'ignored' WHERE video_id = 'aaaaaaaaaa1'")
    conn.commit()
    body = metrics.render(conn)
    conn.close()
    assert 'vibarr_videos_total{status="ignored"} 1' in body
    assert 'vibarr_videos_total{status="rejected"} 0' in body
