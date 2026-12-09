"""YouTube Music adapter: the two-step chain, the OMV filter and the shelf views join."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from pathlib import Path

import pytest
import tenacity.nap

from vibarr.adapters.base import AdapterError
from vibarr.adapters.ytmusic import OMV, YtMusicAdapter, parse_views

FIXTURES = Path(__file__).parent / "fixtures" / "ytmusic"
CHANNEL = "UCFIXTURE0000000000000A1"


def fixture(name: str) -> dict[str, object]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class FakeYTMusic:
    """Replay of the two documented calls; no socket anywhere."""

    def __init__(
        self,
        artist: Mapping[str, object],
        playlist: Mapping[str, object],
        *,
        failures: int = 0,
        delay_s: float = 0.0,
    ) -> None:
        self._artist = artist
        self._playlist = playlist
        self._failures = failures
        self._delay_s = delay_s
        self.calls: list[str] = []

    def get_artist(self, channel_id: str) -> Mapping[str, object]:
        self.calls.append(f"get_artist:{channel_id}")
        if self._delay_s:
            time.sleep(self._delay_s)
        if self._failures:
            self._failures -= 1
            raise RuntimeError("invented upstream failure")
        return self._artist

    def get_playlist(self, playlist_id: str, limit: int | None = None) -> Mapping[str, object]:
        del limit
        self.calls.append(f"get_playlist:{playlist_id}")
        return self._playlist


def adapter(client: FakeYTMusic, **kwargs: object) -> YtMusicAdapter:
    return YtMusicAdapter(client, attempts=1, **kwargs)  # type: ignore[arg-type]


def test_two_step_chain_returns_only_official_music_videos() -> None:
    client = FakeYTMusic(fixture("artist_shelf.json"), fixture("videos_playlist.json"))
    videos = adapter(client).artist_videos(CHANNEL)
    assert [video.video_id for video in videos] == ["aaaaaaaaaa1", "aaaaaaaaaa2", "aaaaaaaaaa5"]
    assert all(video.video_type == OMV for video in videos)
    # the ATV row and the UGC row are skipped, not scored
    assert "aaaaaaaaaa3" not in {video.video_id for video in videos}
    assert "aaaaaaaaaa4" not in {video.video_id for video in videos}
    assert client.calls == [
        f"get_artist:{CHANNEL}",
        "get_playlist:VLPLFIXTUREVIDEOS0001",
    ]


def test_views_come_from_the_shelf_join_and_are_normalised() -> None:
    client = FakeYTMusic(fixture("artist_shelf.json"), fixture("videos_playlist.json"))
    videos = {video.video_id: video for video in adapter(client).artist_videos(CHANNEL)}
    assert videos["aaaaaaaaaa1"].views == 1234
    assert videos["aaaaaaaaaa2"].views == 2400000000
    # present in the playlist but absent from the shelf: unknown, not zero
    assert videos["aaaaaaaaaa5"].views is None
    assert videos["aaaaaaaaaa1"].duration_s == 212
    assert videos["aaaaaaaaaa1"].thumb_url is not None


def test_parse_views_handles_every_documented_shape() -> None:
    assert parse_views("358M") == 358_000_000
    assert parse_views("2.4B") == 2_400_000_000
    assert parse_views("211K") == 211_000
    assert parse_views("1,234") == 1234
    assert parse_views(4321) == 4321
    assert parse_views("No views") is None
    assert parse_views(None) is None
    assert parse_views(True) is None


def test_artist_without_a_videos_shelf_returns_nothing() -> None:
    client = FakeYTMusic({"name": "Artist Two"}, {})
    assert adapter(client).artist_videos(CHANNEL) == ()


def test_transient_failure_is_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tenacity.nap, "sleep", lambda _seconds: None)
    client = FakeYTMusic(fixture("artist_shelf.json"), fixture("videos_playlist.json"), failures=1)
    videos = YtMusicAdapter(client, attempts=2).artist_videos(CHANNEL)
    assert len(videos) == 3
    assert client.calls.count(f"get_artist:{CHANNEL}") == 2


def test_persistent_failure_raises_a_classified_adapter_error() -> None:
    client = FakeYTMusic(fixture("artist_shelf.json"), fixture("videos_playlist.json"), failures=5)
    with pytest.raises(AdapterError) as error:
        adapter(client).artist_videos(CHANNEL)
    assert error.value.error_class == "transport"


def test_a_hung_call_is_bounded_by_the_timeout() -> None:
    client = FakeYTMusic(fixture("artist_shelf.json"), fixture("videos_playlist.json"), delay_s=0.5)
    bounded = YtMusicAdapter(client, attempts=1, timeout_s=0.05)
    started = time.monotonic()
    with pytest.raises(AdapterError) as error:
        bounded.artist_videos(CHANNEL)
    assert error.value.error_class == "transport"
    assert time.monotonic() - started < 0.45
