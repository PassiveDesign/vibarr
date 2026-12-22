"""NFO, artwork and tag tests: Kodi shape, cleaned summary, folder-art rule, mutagen embed."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from xml.etree import ElementTree

import pytest

from vibarr import faststart, nfo, storage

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


MOVIE_META = nfo.Metadata(
    video_id="aaaaaaaaaa1",
    title="Artist One - Song One (Official Music Video)",
    artist="Artist One",
    song_title="Song One",
    content_type="live",
    label="Fixture Label",
    director="Fixture Director",
    release_date="2026-01-02",
    summary="Official video.",
    year=2010,
)


def test_movie_nfo_maps_every_documented_tag() -> None:
    document = ElementTree.fromstring(nfo.movie_nfo_xml(MOVIE_META))
    assert document.tag == "movie"
    assert document.findtext("title") == "Song One"
    assert document.findtext("originaltitle") == "Artist One - Song One (Official Music Video)"
    assert document.findtext("plot") == "Official video."
    assert document.findtext("premiered") == "2026-01-02"
    assert document.findtext("year") == "2010"
    assert document.findtext("studio") == "Fixture Label"
    assert document.findtext("director") == "Fixture Director"
    assert document.findtext("set/name") == "Artist One"
    assert [genre.text for genre in document.findall("genre")] == ["Live", "Music Video"]


def test_movie_nfo_omits_empty_elements() -> None:
    meta = nfo.Metadata(
        video_id="aaaaaaaaaa2",
        title="Raw Title",
        artist="Artist One",
        song_title="Song Two",
        content_type="music_video",
        label=None,
        director=None,
        release_date=None,
        summary=None,
        year=None,
    )
    document = ElementTree.fromstring(nfo.movie_nfo_xml(meta))
    assert document.find("studio") is None
    assert document.find("director") is None
    assert document.find("premiered") is None
    assert document.find("plot") is None
    assert document.find("year") is None
    assert document.findtext("title") == "Song Two"
    assert document.findtext("originaltitle") == "Raw Title"
    assert document.findtext("set/name") == "Artist One"
    assert document.findtext("uniqueid") == "aaaaaaaaaa2"


def test_movie_nfo_escapes_xml_text() -> None:
    meta = nfo.Metadata(
        video_id="aaaaaaaaaa3",
        title="A & B <c>",
        artist="AC/DC",
        song_title='Rock & Roll <Live> "Cut"',
        content_type="music_video",
        summary="Plot with & and <tags> and > signs.",
    )
    document = ElementTree.fromstring(nfo.movie_nfo_xml(meta))
    assert document.findtext("title") == 'Rock & Roll <Live> "Cut"'
    assert document.findtext("originaltitle") == "A & B <c>"
    assert document.findtext("plot") == "Plot with & and <tags> and > signs."
    assert document.findtext("set/name") == "AC/DC"


def test_movie_nfo_genres_for_music_video_are_just_music_video() -> None:
    document = ElementTree.fromstring(nfo.movie_nfo_xml(META))
    assert [genre.text for genre in document.findall("genre")] == ["Music Video"]


def test_movie_nfo_has_one_vibarr_uniqueid_and_no_musicvideo_root() -> None:
    document = ElementTree.fromstring(nfo.movie_nfo_xml(MOVIE_META))
    assert document.tag == "movie"
    assert document.find("musicvideo") is None
    uniqueids = document.findall("uniqueid")
    assert len(uniqueids) == 1
    assert uniqueids[0].get("type") == "vibarr"
    assert uniqueids[0].get("default") == "true"
    assert uniqueids[0].text == "aaaaaaaaaa1"


def test_nfo_xml_defaults_to_the_kodi_profile() -> None:
    assert nfo.nfo_xml(META) == nfo.nfo_xml(META, profile="kodi")
    assert nfo.nfo_xml(META).startswith(
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<musicvideo>'
    )
    assert ElementTree.fromstring(nfo.nfo_xml(META, profile="plex")).tag == "movie"


def test_plex_artwork_uses_the_documented_shared_folder_names(tmp_path: Path) -> None:
    video = tmp_path / "Artist One - Song One-video.mp4"
    video.write_bytes(b"\x00")
    thumb = tmp_path / "upload.jpg"
    thumb.write_bytes(b"\xff\xd8thumb")

    written = nfo.write_artwork(video, thumb, folder_art=True, profile="plex")
    assert written == (
        tmp_path / "Artist One - Song One-video.jpg",
        tmp_path / "Artist One - Song One-video-fanart.jpg",
    )
    for path in written:
        assert path.read_bytes() == b"\xff\xd8thumb"
    assert not (tmp_path / "Artist One - Song One-video-thumb.jpg").exists()
    assert not (tmp_path / "poster.jpg").exists()
    assert not (tmp_path / "fanart.jpg").exists()


def test_kodi_artwork_is_unchanged(tmp_path: Path) -> None:
    video = tmp_path / "Artist One - Song One-video.mp4"
    video.write_bytes(b"\x00")
    thumb = tmp_path / "upload.jpg"
    thumb.write_bytes(b"\xff\xd8thumb")

    written = nfo.write_artwork(video, thumb, folder_art=True, profile="kodi")
    assert written == (
        tmp_path / "Artist One - Song One-video-thumb.jpg",
        tmp_path / "poster.jpg",
        tmp_path / "fanart.jpg",
    )


def test_plex_artwork_without_a_thumbnail_writes_nothing(tmp_path: Path) -> None:
    video = tmp_path / "x-video.mp4"
    video.write_bytes(b"\x00")
    assert nfo.write_artwork(video, None, folder_art=True, profile="plex") == ()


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
    assert faststart.check(video)[0] is True
    from mutagen.mp4 import MP4

    tags = MP4(str(video)).tags
    assert tags is not None
    assert tags["\xa9nam"] == ["Song One"]
    assert tags["\xa9ART"] == ["Artist One"]
    assert tags["----:com.apple.iTunes:VIDEO_ID"][0].decode("utf-8") == "aaaaaaaaaa1"


SERIES_META = nfo.Metadata(
    video_id="aaaaaaaaaa1",
    title="Artist One - Song One (Official Music Video)",
    artist="Artist One",
    song_title="Song One",
    content_type="music_video",
    director="Fixture Director",
    release_date="2026-01-02",
    summary="Official video.",
    artist_mbid="mbid-1",
    episode_number=2,
)


def test_episode_nfo_xml_carries_the_episodedetails_fields() -> None:
    text = nfo.episode_nfo_xml(SERIES_META)
    assert text.startswith(
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<episodedetails>\n'
    )
    document = ElementTree.fromstring(text)
    assert document.tag == "episodedetails"
    assert document.findtext("title") == "Song One"
    assert document.findtext("showtitle") == "Artist One"
    assert document.findtext("season") == "1"
    assert document.findtext("episode") == "2"
    assert document.findtext("plot") == "Official video."
    assert document.findtext("aired") == "2026-01-02"
    assert document.findtext("premiered") == "2026-01-02"
    assert document.findtext("director") == "Fixture Director"
    uniqueid = document.find("uniqueid")
    assert uniqueid is not None
    assert uniqueid.get("type") == "vibarr"
    assert uniqueid.get("default") == "true"
    assert uniqueid.text == "aaaaaaaaaa1"
    assert nfo.nfo_xml(SERIES_META, profile="plex-series") == text

    without_number = nfo.Metadata(
        video_id="aaaaaaaaaa1",
        title="Raw",
        artist="Artist One",
        song_title="Song One",
        content_type="music_video",
    )
    bare = ElementTree.fromstring(nfo.episode_nfo_xml(without_number))
    assert bare.find("episode") is None
    assert bare.findtext("season") == "1"


def test_series_nfo_xml_escapes_markup_and_omits_empty_elements() -> None:
    meta = nfo.Metadata(
        video_id="aaaaaaaaaa3",
        title="Raw",
        artist="AC/DC & <Friends>",
        song_title='Rock & Roll <Live> "Cut"',
        content_type="music_video",
        summary="Plot with & and <tags> and > signs.",
        episode_number=3,
    )
    document = ElementTree.fromstring(nfo.episode_nfo_xml(meta))
    assert document.findtext("title") == 'Rock & Roll <Live> "Cut"'
    assert document.findtext("showtitle") == "AC/DC & <Friends>"
    assert document.findtext("plot") == "Plot with & and <tags> and > signs."
    assert document.find("aired") is None
    assert document.find("premiered") is None
    assert document.find("director") is None

    empty = nfo.Metadata(
        video_id="aaaaaaaaaa4",
        title="Raw",
        artist="Artist One",
        song_title="Song Two",
        content_type="music_video",
    )
    bare = ElementTree.fromstring(nfo.episode_nfo_xml(empty))
    for tag in ("plot", "aired", "premiered", "director", "episode"):
        assert bare.find(tag) is None
    assert bare.find("uniqueid") is not None

    show = nfo.ShowMeta(
        artist_id=3,
        artist_name="AC/DC & <Friends>",
        overview='Bio & <x> "y"',
        genres=(),
    )
    show_doc = ElementTree.fromstring(nfo.show_nfo_xml(show))
    assert show_doc.findtext("plot") == 'Bio & <x> "y"'
    assert show_doc.find("premiered") is None
    assert show_doc.findall("genre") == []
    assert show_doc.find("uniqueid") is not None


def test_show_nfo_xml_uses_the_mbid_uniqueid_when_known_else_the_artist_id() -> None:
    show = nfo.ShowMeta(
        artist_id=7,
        artist_name="Artist One",
        artist_mbid="mbid-1",
        overview="Bio with https://example.test/x",
        premiered="2010-05-01",
        genres=("Music Video", "Live"),
    )
    document = ElementTree.fromstring(nfo.show_nfo_xml(show))
    assert document.tag == "tvshow"
    assert document.findtext("title") == "Artist One"
    assert document.findtext("plot") == "Bio with"
    assert document.findtext("premiered") == "2010-05-01"
    assert [genre.text for genre in document.findall("genre")] == ["Music Video", "Live"]
    uniqueids = document.findall("uniqueid")
    assert len(uniqueids) == 1
    assert uniqueids[0].get("type") == "musicbrainz"
    assert uniqueids[0].get("default") == "true"
    assert uniqueids[0].text == "mbid-1"

    fallback = ElementTree.fromstring(
        nfo.show_nfo_xml(nfo.ShowMeta(artist_id=7, artist_name="Artist One"))
    )
    fallback_ids = fallback.findall("uniqueid")
    assert len(fallback_ids) == 1
    assert fallback_ids[0].get("type") == "vibarr"
    assert fallback_ids[0].get("default") == "true"
    assert fallback_ids[0].text == "vibarr-artist-7"


def test_nfo_xml_dispatches_the_plex_series_profile_to_episodedetails() -> None:
    assert ElementTree.fromstring(nfo.nfo_xml(META, profile="plex-series")).tag == (
        "episodedetails"
    )
    assert ElementTree.fromstring(nfo.nfo_xml(META, profile="plex")).tag == "movie"
    assert ElementTree.fromstring(nfo.nfo_xml(META, profile="kodi")).tag == "musicvideo"
    assert nfo.nfo_xml(META) == nfo.nfo_xml(META, profile="kodi")


def test_write_artwork_in_the_series_profile_writes_only_the_episode_jpg(tmp_path: Path) -> None:
    season = tmp_path / "Artist One" / "Season 01"
    season.mkdir(parents=True)
    video = season / "Artist One - S01E01 - Song One.mp4"
    video.write_bytes(b"\x00")
    thumb = tmp_path / "upload.jpg"
    thumb.write_bytes(b"\xff\xd8series-thumb")

    written = nfo.write_artwork(video, thumb, folder_art=True, profile="plex-series")
    assert written == (season / "Artist One - S01E01 - Song One.jpg",)
    assert written[0].read_bytes() == b"\xff\xd8series-thumb"
    assert not (season / "Artist One - S01E01 - Song One-thumb.jpg").exists()
    assert not (season / "Artist One - S01E01 - Song One-fanart.jpg").exists()
    assert not (season / "poster.jpg").exists()
    assert not (season / "fanart.jpg").exists()
    assert not (tmp_path / "Artist One" / "poster.jpg").exists()
    assert nfo.write_artwork(video, None, folder_art=True, profile="plex-series") == ()


FORBIDDEN = "\x00\x08\x1b\ud800\ufffe"


def test_every_nfo_document_drops_characters_xml_forbids() -> None:
    meta = nfo.Metadata(
        video_id=f"aaaaaaaaaa1{FORBIDDEN}",
        title=f"Raw{FORBIDDEN}",
        artist=f"Artist{FORBIDDEN} One",
        song_title=f"Song{FORBIDDEN} One",
        content_type="music_video",
        album=f"Album{FORBIDDEN}",
        label=f"Label{FORBIDDEN}",
        director=f"Director{FORBIDDEN}",
        summary=f"Plot{FORBIDDEN} text\t\U0001f3b5",
        genres=(f"Live{FORBIDDEN}",),
        channel=f"Channel{FORBIDDEN}",
        episode_number=1,
    )
    show = nfo.ShowMeta(
        artist_id=1,
        artist_name=f"Artist{FORBIDDEN} One",
        artist_mbid=f"mbid-1{FORBIDDEN}",
        overview=f"Bio{FORBIDDEN}",
        genres=(f"Live{FORBIDDEN}",),
    )
    kodi, plex, series, tvshow = (
        ElementTree.fromstring(text.encode("utf-8"))
        for text in (
            nfo.nfo_xml(meta),
            nfo.nfo_xml(meta, profile="plex"),
            nfo.nfo_xml(meta, profile="plex-series"),
            nfo.show_nfo_xml(show),
        )
    )
    assert [doc.findtext("title") for doc in (kodi, plex, series)] == ["Song One"] * 3
    assert [doc.findtext("uniqueid") for doc in (kodi, plex, series)] == ["aaaaaaaaaa1"] * 3
    assert kodi.findtext("plot") == "Plot text\t\U0001f3b5"
    assert kodi.findtext("genre") == "Live"
    assert plex.findtext("set/name") == "Artist One"
    assert tvshow.findtext("title") == "Artist One"
    assert tvshow.findtext("genre") == "Live"
    assert tvshow.findtext("uniqueid") == "mbid-1"


def test_nfo_omits_an_element_left_empty_by_the_cleanup() -> None:
    meta = nfo.Metadata(
        video_id="aaaaaaaaaa1",
        title="Raw",
        artist="Artist One",
        song_title="Song One",
        content_type="music_video",
        summary="\x08",
    )
    assert ElementTree.fromstring(nfo.nfo_xml(meta)).find("plot") is None


def test_kodi_artwork_goes_through_the_atomic_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = tmp_path / "Artist One - Song One-video.mp4"
    upload = tmp_path / "upload.jpg"
    upload.write_bytes(b"\xff\xd8thumb")
    copied: list[Path] = []
    original = storage.atomic_copy

    def recording(source: Path, target: Path) -> bool:
        copied.append(target)
        return original(source, target)

    monkeypatch.setattr(storage, "atomic_copy", recording)
    written = nfo.write_artwork(video, upload, folder_art=True)
    assert len(written) == 3
    assert tuple(copied) == written
