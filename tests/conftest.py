"""Shared fixtures: a hard no-network guard, a temporary database and settings."""

from __future__ import annotations

import socket
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from vibarr.config import Settings, load_settings

TEST_API_KEY = "test-api-key"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Any accidental outbound connection fails the test run loudly."""

    def blocked(*args: object, **kwargs: object) -> None:
        raise RuntimeError("network access is disabled in tests")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    yield
    monkeypatch.undo()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Settings pointing every writable path at a temporary directory."""
    environ = {
        "VIBARR_DB_PATH": str(tmp_path / "config" / "vibarr.db"),
        "VIBARR_MUSIC_DIR": str(tmp_path / "music"),
        "VIBARR_MUSICVIDEOS_DIR": str(tmp_path / "musicvideos"),
        "VIBARR_API_KEY": TEST_API_KEY,
    }
    return load_settings(environ)


@pytest.fixture
def library(tmp_path: Path) -> Iterator[tuple[Settings, sqlite3.Connection]]:
    """A migrated database with one artist, one track and one approved video (M3 tests)."""
    from tests.m3_fixtures import connect, m3_settings, seed_library

    settings = m3_settings(tmp_path)
    conn = connect(settings)
    seed_library(conn, settings)
    yield settings, conn
    conn.close()
