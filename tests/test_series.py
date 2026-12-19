"""Series-layout data helpers: persisted episode numbers, show metadata, series sidecars."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from xml.etree import ElementTree

import pytest
from m3_fixtures import NOW, connect, m3_settings, mp4_bytes, seed_library

from vibarr import db, download, nfo, series
from vibarr.config import Settings

THUMB_BYTES = b"\xff\xd8\xff\xe0fixture-thumb"


def _series_target(settings: Settings, show: str, episode: str) -> Path:
    return settings.musicvideos_dir / show / "Season 01" / episode


def _seed_series_video(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    artist_id: int = 1,
    artist_name: str = "Artist One",
    video_id: str = "aaaaaaaaaa1",
    song: str = "Song One",
    episode_number: int | None = None,
    published_at: str | None = "2020-01-01T00:00:00Z",
    create_file: bool = True,
) -> Path:
    """Seed one placed video at ``<show>/Season 01/<episode>`` and return its path."""
    seed_library(
        conn,
        settings,
        artist_id=artist_id,
        artist_name=artist_name,
        video_id=video_id,
        song_title=song,
        track_filename=f"{artist_name} - Album One - 01 - {song}.flac",
        status="downloaded",
        decision="auto",
    )
    target = _series_target(
        settings,
        artist_name,
        f"{artist_name} - S01E{episode_number or 1:02d} - {song}.mp4",
    )
    if create_file:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(mp4_bytes())
    conn.execute(
        "UPDATE video SET path = ?, status = 'downloaded', published_at = ?, "
        "downloaded_at = ?, quality = ?, episode_number = ? WHERE video_id = ?",
        (str(target), published_at, NOW, "1080p", episode_number, video_id),
    )
    conn.commit()
    return target


def test_pending_episode_number_returns_the_persisted_number_or_the_next_one(
    tmp_path: Path,
) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    _seed_series_video(conn, settings, video_id="aaaaaaaaaa1", song="Song One", episode_number=1)
    _seed_series_video(conn, settings, video_id="aaaaaaaaaa2", song="Song Two", episode_number=2)
    seed_library(
        conn,
        settings,
        video_id="aaaaaaaaaa3",
        song_title="Song Three",
        track_filename="Artist One - Album One - 03 - Song Three.flac",
        status="discovered",
        decision="auto",
    )
    pending = download.load_video(conn, "aaaaaaaaaa3")
    assert pending.episode_number is None
    assert series.pending_episode_number(conn, pending) == 3
    row = conn.execute("SELECT episode_number FROM video WHERE video_id = 'aaaaaaaaaa3'").fetchone()
    assert row is not None and row["episode_number"] is None
    assert series.pending_episode_number(conn, download.load_video(conn, "aaaaaaaaaa2")) == 2
    conn.close()


def test_ensure_episode_number_persists_the_next_number_per_artist(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings, video_id="aaaaaaaaaa1", song_title="Song One")
    seed_library(
        conn,
        settings,
        video_id="aaaaaaaaaa2",
        song_title="Song Two",
        track_filename="Artist One - Album One - 02 - Song Two.flac",
    )
    seed_library(
        conn,
        settings,
        artist_id=2,
        artist_name="Artist Two",
        video_id="bbbbbbbbbb1",
        song_title="Song One",
        track_filename="Artist Two - Album One - 01 - Song One.flac",
    )

    assert series.ensure_episode_number(conn, download.load_video(conn, "aaaaaaaaaa1")) == 1
    assert series.ensure_episode_number(conn, download.load_video(conn, "aaaaaaaaaa2")) == 2
    assert series.ensure_episode_number(conn, download.load_video(conn, "bbbbbbbbbb1")) == 1

    rows = {
        str(row["video_id"]): int(row["episode_number"])
        for row in conn.execute("SELECT video_id, episode_number FROM video ORDER BY video_id")
    }
    assert rows == {"aaaaaaaaaa1": 1, "aaaaaaaaaa2": 2, "bbbbbbbbbb1": 1}
    conn.close()


def test_ensure_episode_number_never_renumbers_an_assigned_video(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings, video_id="aaaaaaaaaa1", song_title="Song One")
    seed_library(
        conn,
        settings,
        video_id="aaaaaaaaaa2",
        song_title="Song Two",
        track_filename="Artist One - Album One - 02 - Song Two.flac",
    )
    assert series.ensure_episode_number(conn, download.load_video(conn, "aaaaaaaaaa1")) == 1
    assert series.ensure_episode_number(conn, download.load_video(conn, "aaaaaaaaaa2")) == 2

    assert series.ensure_episode_number(conn, download.load_video(conn, "aaaaaaaaaa1")) == 1

    seed_library(
        conn,
        settings,
        video_id="aaaaaaaaaa3",
        song_title="Song Three",
        track_filename="Artist One - Album One - 03 - Song Three.flac",
    )
    conn.execute("UPDATE video SET episode_number = 5 WHERE video_id = 'aaaaaaaaaa3'")
    conn.commit()
    assert series.ensure_episode_number(conn, download.load_video(conn, "aaaaaaaaaa3")) == 5

    rows = {
        str(row["video_id"]): int(row["episode_number"])
        for row in conn.execute("SELECT video_id, episode_number FROM video ORDER BY video_id")
    }
    assert rows == {"aaaaaaaaaa1": 1, "aaaaaaaaaa2": 2, "aaaaaaaaaa3": 5}
    conn.close()


def test_show_meta_assembles_title_mbid_overview_premiered_and_genres(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(
        conn,
        settings,
        video_id="aaaaaaaaaa1",
        song_title="Song One",
        content_type="music_video",
        status="downloaded",
        decision="auto",
    )
    conn.execute(
        "UPDATE artist SET mbid = 'mbid-1', overview = 'Bio with https://example.test/x' "
        "WHERE id = 1"
    )
    conn.execute(
        "UPDATE video SET published_at = '2020-05-01T00:00:00Z' WHERE video_id = 'aaaaaaaaaa1'"
    )
    seed_library(
        conn,
        settings,
        video_id="aaaaaaaaaa2",
        song_title="Song Two",
        track_filename="Artist One - Album One - 02 - Song Two.flac",
        content_type="live",
        status="downloaded",
        decision="auto",
    )
    conn.execute(
        "UPDATE video SET published_at = '2021-03-04T00:00:00Z' WHERE video_id = 'aaaaaaaaaa2'"
    )
    seed_library(
        conn,
        settings,
        video_id="aaaaaaaaaa3",
        song_title="Song Three",
        track_filename="Artist One - Album One - 03 - Song Three.flac",
        content_type="interview",
        status="discovered",
        decision="auto",
    )
    conn.execute(
        "UPDATE video SET published_at = '2019-01-01T00:00:00Z' WHERE video_id = 'aaaaaaaaaa3'"
    )
    conn.commit()

    show = series.show_meta(conn, 1)
    assert show.artist_id == 1
    assert show.artist_name == "Artist One"
    assert show.artist_mbid == "mbid-1"
    assert show.overview == "Bio with https://example.test/x"
    assert show.premiered == "2020-05-01"
    assert show.genres == ("Music Video", "Live")

    seed_library(
        conn,
        settings,
        artist_id=3,
        artist_name="Artist Three",
        video_id="cccccccccc1",
        song_title="Song One",
        with_track=False,
        status="discovered",
        decision="auto",
    )
    bare = series.show_meta(conn, 3)
    assert bare.artist_mbid is None
    assert bare.premiered is None
    assert bare.genres == ("Music Video",)

    with pytest.raises(LookupError):
        series.show_meta(conn, 99)
    conn.close()


def test_write_series_sidecars_writes_the_full_set_and_is_idempotent(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    target = _seed_series_video(conn, settings, episode_number=1)
    video = download.load_video(conn, "aaaaaaaaaa1")
    meta = series.placed_metadata(video, target)
    thumb = tmp_path / "thumb.jpg"
    thumb.write_bytes(THUMB_BYTES)

    written = nfo.write_series_sidecars(settings, conn, 1, target, meta, thumb)
    show_dir = target.parent.parent
    episode_nfo = target.with_suffix(".nfo")
    episode_jpg = target.with_suffix(".jpg")
    tvshow = show_dir / "tvshow.nfo"
    poster = show_dir / "poster.jpg"
    fanart = show_dir / "fanart.jpg"
    season_poster = target.parent / "Season01.jpg"
    assert written == (episode_nfo, episode_jpg, tvshow, poster, fanart, season_poster)

    episode_doc = ElementTree.fromstring(episode_nfo.read_text(encoding="utf-8"))
    assert episode_doc.tag == "episodedetails"
    assert episode_doc.findtext("episode") == "1"
    assert episode_doc.findtext("title") == "Song One"
    assert episode_jpg.read_bytes() == THUMB_BYTES
    show_doc = ElementTree.fromstring(tvshow.read_text(encoding="utf-8"))
    assert show_doc.tag == "tvshow"
    assert show_doc.findtext("title") == "Artist One"
    uniqueid = show_doc.find("uniqueid")
    assert uniqueid is not None
    assert uniqueid.get("type") == "vibarr"
    assert uniqueid.get("default") == "true"
    assert uniqueid.text == "vibarr-artist-1"
    for art in (poster, fanart, season_poster):
        assert art.read_bytes() == THUMB_BYTES
    assert not (target.parent / f"{target.stem}-thumb.jpg").exists()
    assert not (target.parent / f"{target.stem}-fanart.jpg").exists()
    assert not (target.parent / "poster.jpg").exists()

    mtimes = {path: path.stat().st_mtime_ns for path in written}
    assert nfo.write_series_sidecars(settings, conn, 1, target, meta, thumb) == ()
    for path, mtime in mtimes.items():
        assert path.stat().st_mtime_ns == mtime
    conn.close()


def test_write_series_sidecars_keeps_existing_show_art_and_refreshes_a_changed_tvshow_nfo(
    tmp_path: Path,
) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    target = _seed_series_video(conn, settings, episode_number=1)
    media_before = target.read_bytes()
    video = download.load_video(conn, "aaaaaaaaaa1")
    meta = series.placed_metadata(video, target)
    thumb = tmp_path / "thumb.jpg"
    thumb.write_bytes(THUMB_BYTES)
    show_dir = target.parent.parent
    poster = show_dir / "poster.jpg"
    poster.write_bytes(b"existing-poster")

    first = nfo.write_series_sidecars(settings, conn, 1, target, meta, thumb)
    assert poster.read_bytes() == b"existing-poster"
    assert poster not in first
    assert (show_dir / "fanart.jpg").is_file()
    assert target.read_bytes() == media_before

    conn.execute("UPDATE artist SET overview = 'Changed overview' WHERE id = 1")
    conn.commit()
    second = nfo.write_series_sidecars(settings, conn, 1, target, meta, thumb)
    assert second == (show_dir / "tvshow.nfo",)
    assert "Changed overview" in (show_dir / "tvshow.nfo").read_text(encoding="utf-8")

    # thumbnail=None writes the NFOs only.
    other = _seed_series_video(
        conn,
        settings,
        artist_id=2,
        artist_name="Artist Two",
        video_id="bbbbbbbbbb1",
        song="Song Two",
        episode_number=1,
    )
    other_video = download.load_video(conn, "bbbbbbbbbb1")
    other_meta = series.placed_metadata(other_video, other)
    other_written = nfo.write_series_sidecars(settings, conn, 2, other, other_meta, None)
    assert set(other_written) == {
        other.with_suffix(".nfo"),
        other.parent.parent / "tvshow.nfo",
    }
    assert not other.with_suffix(".jpg").exists()
    assert not (other.parent.parent / "poster.jpg").exists()
    assert target.read_bytes() == media_before
    conn.close()


def test_write_series_sidecars_refuses_a_target_outside_the_season_layout(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    seed_library(conn, settings, status="downloaded", decision="auto")
    meta = nfo.Metadata(
        video_id="aaaaaaaaaa1",
        title="Raw",
        artist="Artist One",
        song_title="Song One",
        content_type="music_video",
        episode_number=1,
    )
    bad_targets = (
        settings.musicvideos_dir / "Artist One" / "Artist One - Song One.mp4",
        settings.music_dir / "Artist One" / "Album One (2010)" / "Artist One - Song One.mp4",
        settings.musicvideos_dir / "Season 01" / "Artist One - S01E01 - Song One.mp4",
    )
    for target in bad_targets:
        target.parent.mkdir(parents=True, exist_ok=True)
        with pytest.raises(ValueError) as excinfo:
            nfo.write_series_sidecars(settings, conn, 1, target, meta, None)
        assert isinstance(excinfo.value, ValueError)
        assert not target.with_suffix(".nfo").exists()
        assert not (target.parent.parent / "tvshow.nfo").exists()
    conn.close()


def test_concurrent_write_series_sidecars_for_the_same_show_never_raises(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    target_one = _seed_series_video(conn, settings, episode_number=1)
    target_two = _seed_series_video(
        conn,
        settings,
        video_id="aaaaaaaaaa2",
        song="Song Two",
        episode_number=2,
    )
    video_one = download.load_video(conn, "aaaaaaaaaa1")
    video_two = download.load_video(conn, "aaaaaaaaaa2")
    meta_one = series.placed_metadata(video_one, target_one)
    meta_two = series.placed_metadata(video_two, target_two)
    media_one = target_one.read_bytes()
    media_two = target_two.read_bytes()
    thumb = tmp_path / "thumb.jpg"
    thumb.write_bytes(THUMB_BYTES)
    pairs = ((target_one, meta_one), (target_two, meta_two))
    show_dir = target_one.parent.parent
    barrier = threading.Barrier(8)
    errors: list[BaseException] = []

    def writer(index: int) -> None:
        thread_conn = db.connect(settings.db_path)
        try:
            barrier.wait()
            for step in range(5):
                target, meta = pairs[(index + step) % 2]
                nfo.write_series_sidecars(settings, thread_conn, 1, target, meta, thumb)
        except BaseException as exc:  # noqa: BLE001 - the test records every failure
            errors.append(exc)
        finally:
            thread_conn.close()

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    expected_show = nfo.show_nfo_xml(series.show_meta(conn, 1)).encode("utf-8")
    assert (show_dir / "tvshow.nfo").read_bytes() == expected_show
    for art in (
        show_dir / "poster.jpg",
        show_dir / "fanart.jpg",
        target_one.parent / "Season01.jpg",
    ):
        assert art.read_bytes() == THUMB_BYTES
    for target, title in ((target_one, "Song One"), (target_two, "Song Two")):
        document = ElementTree.fromstring(target.with_suffix(".nfo").read_text(encoding="utf-8"))
        assert document.findtext("title") == title
    assert list(target_one.parent.parent.rglob("*.part")) == []
    assert list(target_one.parent.rglob("*.part")) == []
    assert target_one.read_bytes() == media_one
    assert target_two.read_bytes() == media_two
    conn.close()


def test_placed_metadata_reuses_the_info_json_release_date(tmp_path: Path) -> None:
    settings = m3_settings(tmp_path, VIBARR_NFO_PROFILE="plex-series")
    conn = connect(settings)
    target = _seed_series_video(conn, settings, episode_number=1)
    conn.execute("UPDATE artist SET mbid = 'mbid-1' WHERE id = 1")
    conn.commit()
    video = download.load_video(conn, "aaaaaaaaaa1")
    info = target.with_name(f"{target.stem}.info.json")
    info.write_text(json.dumps({"upload_date": "20240517"}), encoding="utf-8")

    meta = series.placed_metadata(video, target)
    assert meta.release_date == "2024-05-17"
    assert meta.episode_number == 1
    assert meta.artist_mbid == "mbid-1"

    info.unlink()
    assert series.placed_metadata(video, target).release_date == "2020-01-01"
    conn.close()
