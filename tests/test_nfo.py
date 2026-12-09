"""NFO, artwork and tag tests: Kodi shape, cleaned summary, folder-art rule, mutagen embed."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from xml.etree import ElementTree

import pytest

from vibarr import nfo

VIDEO = Path("/musicvideos/Artist One/Artist One - Song One-video.mp4")

META = nfo.Metadata(
    video_id="aaaaaaaaaa1",
    title="Artist One - Song One (Official Music Video)",
    artist="Artist One",
    song_title="Song One",
    content_type="music_video",
    album="Album One",
    album_artist="Artist One",
    year=2010,
    track_number=1,
    director="Fixture Director",
    release_date="2026-01-02",
    summary="Official video.",
    source_url="https://www.youtube.com/watch?v=aaaaaaaaaa1",
    channel="Artist One",
    downloaded_at="2026-12-10T00:00:00Z",
    quality="1080p",
)


def test_nfo_xml_carries_the_kodi_musicvideo_fields() -> None:
    document = ElementTree.fromstring(nfo.nfo_xml(META))
    assert document.tag == "musicvideo"
    assert document.findtext("title") == "Song One"
    assert document.findtext("artist") == "Artist One"
    assert document.findtext("album") == "Album One"
    assert document.findtext("albumartist") == "Artist One"
    assert document.findtext("year") == "2010"
    assert document.findtext("track") == "1"
    assert document.findtext("director") == "Fixture Director"
    assert document.findtext("premiered") == "2026-01-02"
    assert document.findtext("plot") == "Official video."
    assert document.findtext("genre") == "Music Video"
    uniqueid = document.find("uniqueid")
    assert uniqueid is not None
    assert uniqueid.get("type") == "youtube"
    assert uniqueid.text == "aaaaaaaaaa1"
    assert document.findtext("source") == "https://www.youtube.com/watch?v=aaaaaaaaaa1"
    assert document.findtext("video_id") == "aaaaaaaaaa1"
    assert document.findtext("channel") == "Artist One"
    assert document.findtext("downloaded_at") == "2026-12-10T00:00:00Z"
    assert document.findtext("quality") == "1080p"


def test_nfo_xml_escapes_markup() -> None:
    meta = nfo.Metadata(
        video_id="aaaaaaaaaa2",
        title="A & B <c>",
        artist="AC/DC",
        song_title='Rock "n" Roll',
        content_type="live",
    )
    document = ElementTree.fromstring(nfo.nfo_xml(meta))
    assert document.findtext("title") == 'Rock "n" Roll'
    assert document.findtext("genre") == "Live"


def test_clean_summary_strips_urls_credits_and_hashtags() -> None:
    cleaned = nfo.clean_summary(
        "Official video.\nDirected by Fixture Director\nhttps://example.test/x #tag\n\n"
        "Follow the artist"
    )
    assert cleaned == "Official video."
    assert nfo.clean_summary(None) is None
    assert nfo.clean_summary("   \n ") is None


def test_clean_summary_caps_length() -> None:
    cleaned = nfo.clean_summary("word " * 1000)
    assert cleaned is not None
    assert len(cleaned) <= nfo.MAX_SUMMARY_CHARS


def test_write_nfo_is_atomic_and_beside_the_video(tmp_path: Path) -> None:
    video = tmp_path / "Artist One - Song One-video.mp4"
    video.write_bytes(b"\x00")
    target = nfo.write_nfo(video, META)
    assert target == video.with_suffix(".nfo")
    assert target.is_file()
    assert not (video.parent / (video.name + ".part")).exists()
    assert "Song One" in target.read_text(encoding="utf-8")


def test_write_artwork_writes_thumb_and_only_owned_folder_art(tmp_path: Path) -> None:
    video = tmp_path / "Artist One - Song One-video.mp4"
    video.write_bytes(b"\x00")
    thumb = tmp_path / "upload.jpg"
    thumb.write_bytes(b"\xff\xd8thumb")

    written = nfo.write_artwork(video, thumb, folder_art=False)
    assert written == (tmp_path / "Artist One - Song One-video-thumb.jpg",)
    assert not (tmp_path / "poster.jpg").exists()
    assert not (tmp_path / "fanart.jpg").exists()

    written_owned = nfo.write_artwork(video, thumb, folder_art=True)
    names = {path.name for path in written_owned}
    assert "poster.jpg" in names
    assert "fanart.jpg" in names


def test_write_artwork_without_a_thumbnail_writes_nothing(tmp_path: Path) -> None:
    video = tmp_path / "x-video.mp4"
    video.write_bytes(b"\x00")
    assert nfo.write_artwork(video, None, folder_art=True) == ()


def test_embed_metadata_never_raises_on_a_non_mp4(tmp_path: Path) -> None:
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not an mp4 at all")
    assert nfo.embed_metadata(broken, META) is False


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_embed_metadata_writes_tags_when_mutagen_can_read_the_file(tmp_path: Path) -> None:
    video = tmp_path / "Artist One - Song One-video.mp4"
    subprocess.run(  # noqa: S603, S607 - local ffmpeg, fixed argv
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=1:size=160x90:rate=5",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            str(video),
        ],
        check=True,
        capture_output=True,
    )
    assert nfo.embed_metadata(video, META) is True
    from mutagen.mp4 import MP4

    tags = MP4(str(video)).tags
    assert tags is not None
    assert tags["\xa9nam"] == ["Song One"]
    assert tags["\xa9ART"] == ["Artist One"]
    assert tags["----:com.apple.iTunes:VIDEO_ID"][0].decode("utf-8") == "aaaaaaaaaa1"
