"""IMVDb adapter: entity videos, the primary-source rule, and clean degradation."""

from __future__ import annotations

from pathlib import Path

import pytest

from vibarr.adapters.base import AdapterError
from vibarr.adapters.imvdb import ImvdbAdapter, entity_id_map, primary_youtube_id

FIXTURES = Path(__file__).parent / "fixtures" / "imvdb"

ROUTES = {
    "GET /api/v1/entity/1?include=artist_videos": "entity_1.json",
    "GET /api/v1/video/10?include=sources": "video_10.json",
    "GET /api/v1/video/11?include=sources": "video_11.json",
    "GET /api/v1/video/12?include=sources": "video_12.json",
}


def adapter() -> ImvdbAdapter:
    return ImvdbAdapter.from_fixtures(FIXTURES, ROUTES)


def test_entity_videos_join_the_primary_youtube_source() -> None:
    videos = adapter().artist_videos(1)
    assert [video.imvdb_id for video in videos] == [10, 11, 12]
    assert videos[0].youtube_id == "aaaaaaaaaa1"
    assert videos[1].youtube_id == "aaaaaaaaaa2"
    # a youtube source that is not primary is not the canonical id
    assert videos[2].youtube_id is None
    assert videos[0].song_title == "Song One"
    assert videos[0].year == 2010
    assert videos[0].director == "Director One"
    assert videos[0].artists == ("Artist One",)


def test_primary_youtube_id_ignores_non_primary_and_numeric_sources() -> None:
    document = {
        "sources": [
            {"source": "vimeo", "source_data": 64611906, "is_primary": False},
            {"source": "youtube", "source_data": "aaaaaaaaaa1", "is_primary": True},
        ]
    }
    assert primary_youtube_id(document) == "aaaaaaaaaa1"
    numeric = {"sources": [{"source": "youtube", "source_data": 123456, "is_primary": True}]}
    assert primary_youtube_id(numeric) == "123456"
    assert primary_youtube_id({"sources": []}) is None


def test_unrecorded_request_fails_loudly() -> None:
    unrecorded = ImvdbAdapter.from_fixtures(FIXTURES, {})
    with pytest.raises(AdapterError) as error:
        unrecorded.artist_videos(1)
    assert error.value.error_class == "fixture_missing"


def test_entity_csv_is_read_leniently(tmp_path: Path) -> None:
    path = tmp_path / "entities.csv"
    path.write_text(
        "mbid,imvdb_entity_id\n"
        "00000000-0000-0000-0000-000000000001,1\n"
        "\n"
        "not-a-row\n"
        "00000000-0000-0000-0000-000000000002,not-a-number\n"
        "00000000-0000-0000-0000-000000000003, 3 \n",
        encoding="utf-8",
    )
    mapping = entity_id_map(path)
    assert mapping == {
        "00000000-0000-0000-0000-000000000001": 1,
        "00000000-0000-0000-0000-000000000003": 3,
    }
    assert entity_id_map(tmp_path / "missing.csv") == {}
