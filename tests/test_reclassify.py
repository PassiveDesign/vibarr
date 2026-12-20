"""The classify-content backfill: title/probe policy pass, placed-sidecar pass, CLI line."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from pathlib import Path

import pytest

from vibarr import cli, db, reclassify, worker
from vibarr.config import Settings, load_settings

NOW = "2026-12-10T00:00:00Z"
REPORT_KEYS = {
    "scanned",
    "updated",
    "unchanged",
    "probed",
    "probe_failed",
    "held",
    "jobs_cancelled",
    "placed_checked",
    "placed_updated",
    "placed_missing",
}


class FakeProber:
    """Scripted prober: records calls, returns per-video titles or fails."""

    def __init__(
        self, titles: Mapping[str, str | None] | None = None, *, fail: bool = False
    ) -> None:
        self._titles = dict(titles or {})
        self._fail = fail
        self.calls: list[str] = []

    def probe_title(self, video_id: str) -> str | None:
        self.calls.append(video_id)
        if self._fail:
            return None
        return self._titles.get(video_id)


def _settings(base: Path, **overrides: str) -> Settings:
    base.mkdir(parents=True, exist_ok=True)
    return load_settings(
        {
            "VIBARR_DB_PATH": str(base / "config" / "vibarr.db"),
            "VIBARR_MUSIC_DIR": str(base / "music"),
            "VIBARR_MUSICVIDEOS_DIR": str(base / "musicvideos"),
            "VIBARR_API_KEY": "test-api-key",
            **overrides,
        }
    )


def _connect(settings: Settings) -> sqlite3.Connection:
    db.migrate(settings.db_path)
    return db.connect(settings.db_path)


def _seed_artist(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO artist (id, name, enabled, has_track_files, created_at, updated_at) "
        "VALUES (1, 'Artist One', 1, 1, ?, ?)",
        (NOW, NOW),
    )


def _seed_video(
    conn: sqlite3.Connection,
    video_id: str,
    *,
    title: str,
    decision: str | None = None,
    status: str = "discovered",
    score: int = 90,
    content_class: str | None = None,
    content_class_source: str | None = None,
    content_class_evidence: str | None = None,
    probed_title: str | None = None,
    probed_at: str | None = None,
    path: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO video (video_id, artist_id, content_type, title, song_title, status, "
        "decision, score, path, content_class, content_class_source, content_class_evidence, "
        "probed_title, probed_at, created_at, updated_at) "
        "VALUES (?, 1, 'music_video', ?, 'Song', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            video_id,
            title,
            status,
            decision,
            score,
            path,
            content_class,
            content_class_source,
            content_class_evidence,
            probed_title,
            probed_at,
            NOW,
            NOW,
        ),
    )


def _video(conn: sqlite3.Connection, video_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM video WHERE video_id = ?", (video_id,)).fetchone()
    assert row is not None
    return row


def test_backfill_classifies_stored_titles_without_network_and_is_idempotent(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path / "backfill")
    conn = _connect(settings)
    try:
        _seed_artist(conn)
        _seed_video(
            conn,
            "aaaaaaaaaa1",
            title="Artist One - Song One (Official Lyric Video)",
            decision="auto",
            status="discovered",
            score=90,
        )
        _seed_video(
            conn,
            "aaaaaaaaaa2",
            title="Artist One - Song Two (Official Lyric Video)",
            decision="auto",
            status="queued",
            score=90,
        )
        _seed_video(
            conn,
            "aaaaaaaaaa3",
            title="Artist One - Song Three (Official Audio)",
            decision=None,
            status="discovered",
            score=70,
        )
        _seed_video(
            conn,
            "aaaaaaaaaa4",
            title="Artist One - Song Four (Official Music Video)",
            decision="auto",
            status="discovered",
            score=95,
        )
        _seed_video(
            conn,
            "aaaaaaaaaa5",
            title="Artist One - Song Five (Official Audio)",
            decision="approved",
            status="discovered",
            score=85,
        )
        _seed_video(
            conn,
            "aaaaaaaaaa6",
            title="Artist One - Song Six (Official Audio)",
            decision="rejected",
            status="rejected",
            score=40,
        )
        cancelled_job = worker.enqueue(conn, "download", {"video_id": "aaaaaaaaaa2"})
        other_job = worker.enqueue(conn, "download", {"video_id": "aaaaaaaaaa4"})
        done_job = worker.enqueue(conn, "download", {"video_id": "aaaaaaaaaa2"})
        conn.execute("UPDATE job SET state = 'done' WHERE id = ?", (done_job,))
        conn.commit()

        report = reclassify.backfill(conn)
        assert report.scanned == 6
        assert report.updated == report.scanned - report.unchanged
        assert report.unchanged == 0
        assert report.updated == 6
        assert report.held == 2
        assert report.jobs_cancelled == 1
        assert report.probed == 0
        assert report.probe_failed == 0
        assert report.placed_checked == 0
        assert report.placed_updated == 0
        assert report.placed_missing == 0

        held_row = _video(conn, "aaaaaaaaaa1")
        assert held_row["decision"] is None
        assert held_row["content_class"] == "official_lyric"
        queued_row = _video(conn, "aaaaaaaaaa2")
        assert queued_row["decision"] is None
        assert queued_row["status"] == "discovered"
        assert queued_row["content_class"] == "official_lyric"
        pending_row = _video(conn, "aaaaaaaaaa3")
        assert pending_row["decision"] is None
        assert pending_row["content_class"] == "official_audio"
        auto_row = _video(conn, "aaaaaaaaaa4")
        assert auto_row["decision"] == "auto"
        assert auto_row["content_class"] == "official_music_video"
        assert _video(conn, "aaaaaaaaaa5")["decision"] == "approved"
        assert _video(conn, "aaaaaaaaaa5")["content_class"] == "official_audio"
        assert _video(conn, "aaaaaaaaaa6")["decision"] == "rejected"

        states = {
            int(row["id"]): str(row["state"])
            for row in conn.execute("SELECT id, state FROM job ORDER BY id").fetchall()
        }
        assert states[cancelled_job] == "cancelled"
        assert states[other_job] == "queued"
        assert states[done_job] == "done"

        second = reclassify.backfill(conn)
        assert second.scanned == 6
        assert second.updated == 0
        assert second.unchanged == second.scanned
        assert second.held == 0
        assert second.jobs_cancelled == 0
        assert second.probed == 0
        assert second.probe_failed == 0
        assert second.placed_checked == 0
        assert second.placed_updated == 0
        assert second.placed_missing == 0
    finally:
        conn.close()


def test_backfill_probe_targets_only_unprobed_auto_and_pending_rows_up_to_the_limit(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path / "probe-a")
    conn = _connect(settings)
    try:
        _seed_artist(conn)
        _seed_video(
            conn,
            "bbbbbbbbbb1",
            title="Artist One - Song One (Official Music Video)",
            decision="auto",
            status="discovered",
            score=95,
            probed_title="Cached Title (Official Music Video)",
            probed_at=NOW,
        )
        _seed_video(
            conn,
            "bbbbbbbbbb2",
            title="Artist One - Song Two",
            decision="rejected",
            status="discovered",
            score=40,
        )
        _seed_video(
            conn,
            "bbbbbbbbbb3",
            title="Artist One - Song Three (Official Video)",
            decision="auto",
            status="discovered",
            score=90,
        )
        _seed_video(
            conn,
            "bbbbbbbbbb4",
            title="Artist One - Song Four (Official Video)",
            decision=None,
            status="discovered",
            score=99,
        )
        _seed_video(
            conn,
            "bbbbbbbbbb5",
            title="Artist One - Song Five (Official Video)",
            decision="auto",
            status="discovered",
            score=85,
        )
        conn.commit()
        prober = FakeProber(
            {
                "bbbbbbbbbb3": "Artist One - Song Three (Official Lyric Video)",
                "bbbbbbbbbb4": "Artist One - Song Four (Official Video)",
                "bbbbbbbbbb5": "Artist One - Song Five (Official Music Video)",
            }
        )
        report = reclassify.backfill(conn, probe=True, limit=2, prober=prober)
        assert prober.calls == ["bbbbbbbbbb3", "bbbbbbbbbb5"]
        assert report.probed == 2
        assert report.probe_failed == 0
        assert report.held == 1
        third = _video(conn, "bbbbbbbbbb3")
        assert third["decision"] is None
        assert third["probed_title"] == "Artist One - Song Three (Official Lyric Video)"
        assert third["probed_at"] is not None
        fifth = _video(conn, "bbbbbbbbbb5")
        assert fifth["probed_title"] == "Artist One - Song Five (Official Music Video)"
        assert fifth["probed_at"] is not None
        assert fifth["decision"] == "auto"
        fourth = _video(conn, "bbbbbbbbbb4")
        assert fourth["probed_title"] is None
        assert fourth["probed_at"] is None
        assert fourth["decision"] is None
    finally:
        conn.close()

    failing = _settings(tmp_path / "probe-b")
    conn = _connect(failing)
    try:
        _seed_artist(conn)
        for index, score in ((1, 90), (2, 80)):
            _seed_video(
                conn,
                f"cccccccccc{index}",
                title=f"Artist One - Song {index} (Official Video)",
                decision="auto",
                status="discovered",
                score=score,
            )
        conn.commit()
        fail_prober = FakeProber(fail=True)
        report = reclassify.backfill(conn, probe=True, limit=2, prober=fail_prober)
        assert len(fail_prober.calls) == 2
        assert report.probed == 0
        assert report.probe_failed == 2
        for index in (1, 2):
            row = _video(conn, f"cccccccccc{index}")
            assert row["probed_at"] is not None
            assert row["probed_title"] is None
        second = reclassify.backfill(conn, probe=True, limit=2, prober=fail_prober)
        assert len(fail_prober.calls) == 2
        assert second.probed == 0
        assert second.probe_failed == 0
    finally:
        conn.close()


def test_backfill_reclassifies_placed_videos_from_info_json_and_skips_missing_sidecars(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path / "placed")
    share = settings.musicvideos_dir / "Artist One"
    share.mkdir(parents=True)
    first_path = share / "Artist One - Song One.mp4"
    second_path = share / "Artist One - Song Two.mp4"
    first_path.write_bytes(b"fixture-mp4-one")
    second_path.write_bytes(b"fixture-mp4-two")
    (share / "Artist One - Song One.info.json").write_text(
        json.dumps({"title": "Artist One - Song One (Official Lyric Video)"}), encoding="utf-8"
    )
    prior_evidence = (
        '{"field": "title", "marker": "official_video", "match": "Official Music Video"}'
    )
    conn = _connect(settings)
    try:
        _seed_artist(conn)
        _seed_video(
            conn,
            "dddddddddd1",
            title="Artist One - Song One",
            decision="auto",
            status="downloaded",
            score=95,
            content_class="official_music_video",
            content_class_source="info_json",
            content_class_evidence=prior_evidence,
            probed_at=NOW,
            probed_title="Artist One - Song One (Official Music Video)",
            path=str(first_path),
        )
        _seed_video(
            conn,
            "dddddddddd2",
            title="Artist One - Song Two",
            decision="auto",
            status="downloaded",
            score=95,
            content_class="official_music_video",
            content_class_source="info_json",
            content_class_evidence=prior_evidence,
            probed_at=NOW,
            probed_title="Artist One - Song Two (Official Music Video)",
            path=str(second_path),
        )
        conn.commit()

        report = reclassify.backfill(conn)
        assert report.placed_checked == 2
        assert report.placed_updated == 1
        assert report.placed_missing == 1
        first = _video(conn, "dddddddddd1")
        assert first["content_class"] == "official_lyric"
        assert first["content_class_source"] == "info_json"
        assert first["decision"] == "auto"
        second = _video(conn, "dddddddddd2")
        assert second["content_class"] == "official_music_video"
        assert second["decision"] == "auto"
        assert first_path.is_file()
        assert second_path.is_file()

        again = reclassify.backfill(conn)
        assert again.placed_checked == 2
        assert again.placed_updated == 0
        assert again.placed_missing == 1
        assert _video(conn, "dddddddddd1")["content_class"] == "official_lyric"
        assert first_path.is_file()
        assert second_path.is_file()
    finally:
        conn.close()


def test_classify_content_cli_prints_one_json_summary_line_and_survives_a_failed_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("VIBARR_DB_PATH", str(tmp_path / "config" / "vibarr.db"))
    monkeypatch.setenv("VIBARR_MUSIC_DIR", str(tmp_path / "music"))
    monkeypatch.setenv("VIBARR_MUSICVIDEOS_DIR", str(tmp_path / "musicvideos"))
    monkeypatch.setenv("VIBARR_API_KEY", "test-api-key")
    settings = load_settings()
    conn = _connect(settings)
    try:
        _seed_artist(conn)
        _seed_video(
            conn,
            "eeeeeeeeee1",
            title="Artist One - Song One (Official Music Video)",
            decision="auto",
            status="discovered",
            score=95,
        )
        conn.commit()
    finally:
        conn.close()

    assert cli.main(["classify-content"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    body = json.loads(lines[0])
    assert set(body) == REPORT_KEYS
    assert body["scanned"] == 1

    assert cli.main(["classify-content", "--probe", "--limit", "1"]) == 0
    second_lines = capsys.readouterr().out.strip().splitlines()
    assert len(second_lines) == 1
    second = json.loads(second_lines[0])
    assert second["probed"] == 0
    assert second["probe_failed"] == 1

    conn = db.connect(settings.db_path)
    try:
        row = _video(conn, "eeeeeeeeee1")
        assert row["probed_at"] is not None
        assert row["probed_title"] is None
        assert row["decision"] == "auto"
    finally:
        conn.close()
