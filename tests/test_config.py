"""Config loader: defaults, fail-fast validation, derived paths, redaction, privilege drop."""

from __future__ import annotations

import io
import json
import logging
import os
import sys
from pathlib import Path

import pydantic
import pytest

from vibarr import cli
from vibarr.config import (
    DEFAULT_SCORE_KEYWORDS,
    RUNTIME_FIELDS,
    SECRET_FIELD_NAMES,
    Settings,
    SettingsError,
    load_settings,
    parse_field,
    startup_warnings,
)
from vibarr.log import (
    REDACTED,
    JsonFormatter,
    RedactionFilter,
    configure_logging,
    job_context,
    redact,
)


def test_defaults() -> None:
    settings = load_settings({})
    assert settings.port == 8484
    assert settings.puid == 1000
    assert settings.pgid == 1000
    assert settings.concurrency == 2
    assert settings.output_mode == "inline"
    assert settings.artist_source == "lidarr"
    assert settings.write_nfo is True
    assert settings.score_keywords == DEFAULT_SCORE_KEYWORDS
    assert settings.api_key == ""


def test_invalid_values_are_all_listed() -> None:
    with pytest.raises(SettingsError) as excinfo:
        load_settings(
            {
                "VIBARR_CONCURRENCY": "9",
                "VIBARR_PORT": "not-a-port",
                "VIBARR_OUTPUT_MODE": "magic",
            }
        )
    message = str(excinfo.value)
    assert "VIBARR_CONCURRENCY: must be 1–4" in message
    assert "VIBARR_PORT: must be an integer" in message
    assert "VIBARR_OUTPUT_MODE: must be one of inline, global, symlink" in message


def test_booleans_csv_and_paths() -> None:
    settings = load_settings(
        {
            "VIBARR_WRITE_NFO": "false",
            "VIBARR_SCORE_KEYWORDS": "live, lyric ,, karaoke",
            "VIBARR_COOKIES_FILE": "",
        }
    )
    assert settings.write_nfo is False
    assert settings.score_keywords == ("live", "lyric", "karaoke")
    assert settings.cookies_file is None


def test_relative_path_is_rejected() -> None:
    with pytest.raises(SettingsError) as excinfo:
        load_settings({"VIBARR_DB_PATH": "vibarr.db"})
    assert "VIBARR_DB_PATH: must be an absolute path" in str(excinfo.value)


def test_timezone_and_quiet_hours_and_cron() -> None:
    with pytest.raises(SettingsError) as excinfo:
        load_settings(
            {
                "VIBARR_TIMEZONE": "Mars/Olympus",
                "VIBARR_QUIET_HOURS": "25:00-26:00",
                "VIBARR_SWEEP_CRON": "every night",
            }
        )
    message = str(excinfo.value)
    assert "VIBARR_TIMEZONE: must be an IANA timezone name" in message
    assert "VIBARR_QUIET_HOURS: must be empty or HH:MM-HH:MM" in message
    assert "VIBARR_SWEEP_CRON: must be a 5-field crontab expression" in message

    accepted = load_settings({"VIBARR_TIMEZONE": "Etc/UTC", "VIBARR_QUIET_HOURS": "23:00-06:30"})
    assert accepted.quiet_hours == "23:00-06:30"


def test_url_validation() -> None:
    with pytest.raises(SettingsError) as excinfo:
        load_settings({"VIBARR_LIDARR_URL": "lidarr:8686"})
    assert "VIBARR_LIDARR_URL: must be an http(s) URL" in str(excinfo.value)


def test_review_min_cannot_exceed_auto_accept() -> None:
    with pytest.raises(SettingsError) as excinfo:
        load_settings({"VIBARR_SCORE_REVIEW_MIN": "90", "VIBARR_SCORE_AUTO_ACCEPT": "80"})
    assert "VIBARR_SCORE_REVIEW_MIN" in str(excinfo.value)


def test_player_client_defaults_to_auto_and_accepts_explicit_clients() -> None:
    assert load_settings({}).ytdlp_player_client == "auto"
    explicit = load_settings({"VIBARR_YTDLP_PLAYER_CLIENT": "tv_embedded"})
    assert explicit.ytdlp_player_client == "tv_embedded"
    chained = load_settings({"VIBARR_YTDLP_PLAYER_CLIENT": "default,tv_embedded"})
    assert chained.ytdlp_player_client == "default,tv_embedded"


@pytest.mark.parametrize(
    "value",
    ["", "TV_EMBEDDED", "web client", "--extractor-args", "youtube:player_client=tv_embedded"],
)
def test_invalid_player_client_is_rejected(value: str) -> None:
    with pytest.raises(SettingsError) as excinfo:
        load_settings({"VIBARR_YTDLP_PLAYER_CLIENT": value})
    assert "VIBARR_YTDLP_PLAYER_CLIENT" in str(excinfo.value)


def test_pot_provider_url_defaults_to_empty() -> None:
    assert load_settings({}).pot_provider_url == ""


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://pot.example.test:4416", "http://pot.example.test:4416"),
        ("https://pot.example.test:4416/", "https://pot.example.test:4416"),
        ("https://pot.example.test/", "https://pot.example.test"),
    ],
)
def test_pot_provider_url_accepts_http_and_https_and_strips_a_trailing_slash(
    raw: str, expected: str
) -> None:
    assert load_settings({"VIBARR_POT_PROVIDER_URL": raw}).pot_provider_url == expected


@pytest.mark.parametrize(
    "value",
    ["pot.example.test:4416", "ftp://pot.example.test:4416", "http://", "not a url"],
)
def test_invalid_pot_provider_url_is_rejected(value: str) -> None:
    with pytest.raises(SettingsError) as excinfo:
        load_settings({"VIBARR_POT_PROVIDER_URL": value})
    assert "VIBARR_POT_PROVIDER_URL: must be an http(s) URL" in str(excinfo.value)


def test_pot_provider_url_error_appears_with_the_other_invalid_variables() -> None:
    with pytest.raises(SettingsError) as excinfo:
        load_settings(
            {"VIBARR_POT_PROVIDER_URL": "pot.example.test:4416", "VIBARR_CONCURRENCY": "0"}
        )
    message = str(excinfo.value)
    assert "VIBARR_POT_PROVIDER_URL: must be an http(s) URL" in message
    assert "VIBARR_CONCURRENCY:" in message


def test_nfo_profile_defaults_to_kodi() -> None:
    assert load_settings({}).nfo_profile == "kodi"


def test_nfo_profile_accepts_kodi_plex_and_plex_series() -> None:
    assert load_settings({"VIBARR_NFO_PROFILE": "kodi"}).nfo_profile == "kodi"
    assert load_settings({"VIBARR_NFO_PROFILE": "plex"}).nfo_profile == "plex"
    assert load_settings({"VIBARR_NFO_PROFILE": "plex-series"}).nfo_profile == "plex-series"


@pytest.mark.parametrize("value", ["Plex", "dvd", ""])
def test_nfo_profile_rejects_other_values(value: str) -> None:
    with pytest.raises(SettingsError) as excinfo:
        load_settings({"VIBARR_NFO_PROFILE": value})
    assert "VIBARR_NFO_PROFILE: must be one of kodi, plex" in str(excinfo.value)


def test_nfo_profile_error_is_collected_with_other_bad_variables() -> None:
    with pytest.raises(SettingsError) as excinfo:
        load_settings({"VIBARR_NFO_PROFILE": "dvd", "VIBARR_CONCURRENCY": "0"})
    message = str(excinfo.value)
    assert "VIBARR_NFO_PROFILE: must be one of kodi, plex, plex-series, got 'dvd'" in message
    assert "VIBARR_CONCURRENCY: must be 1–4" in message


def test_plex_video_section_id_defaults_to_zero_and_parses_an_int() -> None:
    assert load_settings({}).plex_video_section_id == 0
    assert load_settings({"VIBARR_PLEX_VIDEO_SECTION_ID": "0"}).plex_video_section_id == 0
    assert load_settings({"VIBARR_PLEX_VIDEO_SECTION_ID": "11"}).plex_video_section_id == 11


def test_negative_plex_video_section_id_is_rejected() -> None:
    with pytest.raises(SettingsError) as excinfo:
        load_settings({"VIBARR_PLEX_VIDEO_SECTION_ID": "-1"})
    assert "VIBARR_PLEX_VIDEO_SECTION_ID: must be a non-negative integer" in str(excinfo.value)


def test_probe_settings_defaults_overrides_and_bounds() -> None:
    defaults = load_settings({})
    assert defaults.probe_titles is True
    assert defaults.probe_timeout_s == 5
    assert defaults.probe_limit == 500
    overridden = load_settings(
        {
            "VIBARR_PROBE_TITLES": "false",
            "VIBARR_PROBE_TIMEOUT_S": "3",
            "VIBARR_PROBE_LIMIT": "10",
        }
    )
    assert overridden.probe_titles is False
    assert overridden.probe_timeout_s == 3
    assert overridden.probe_limit == 10
    with pytest.raises(SettingsError) as excinfo:
        load_settings({"VIBARR_PROBE_TIMEOUT_S": "0"})
    assert "VIBARR_PROBE_TIMEOUT_S: must be 1–60" in str(excinfo.value)
    with pytest.raises(SettingsError) as excinfo:
        load_settings({"VIBARR_PROBE_TIMEOUT_S": "61"})
    assert "VIBARR_PROBE_TIMEOUT_S: must be 1–60" in str(excinfo.value)
    with pytest.raises(SettingsError) as excinfo:
        load_settings({"VIBARR_PROBE_LIMIT": "0"})
    assert "VIBARR_PROBE_LIMIT: must be 1–100000" in str(excinfo.value)
    with pytest.raises(SettingsError) as excinfo:
        load_settings({"VIBARR_PROBE_TITLES": "maybe"})
    assert "VIBARR_PROBE_TITLES: must be a boolean" in str(excinfo.value)


def test_derived_values(settings: object) -> None:
    from vibarr.config import Settings

    assert isinstance(settings, Settings)
    assert settings.config_dir == settings.db_path.parent
    assert settings.staging_dir == settings.musicvideos_dir / ".staging"
    assert settings.archive_path == settings.config_dir / "download_archive.txt"


def test_secrets_are_never_echoed_in_errors() -> None:
    secret = "correct horse battery staple"
    with pytest.raises(SettingsError) as excinfo:
        load_settings({"VIBARR_CONCURRENCY": "0", "VIBARR_API_KEY": secret})
    assert secret not in str(excinfo.value)


def test_secret_values_excludes_empty(settings: object) -> None:
    from vibarr.config import Settings

    assert isinstance(settings, Settings)
    assert settings.secret_values() == ("test-api-key",)
    for name in SECRET_FIELD_NAMES:
        assert hasattr(settings, name)


def test_settings_are_frozen() -> None:
    settings = load_settings({})
    with pytest.raises(pydantic.ValidationError):
        settings.port = 9999  # type: ignore[misc]


def test_startup_warnings_name_the_missing_variables() -> None:
    warnings = startup_warnings(load_settings({}))
    assert any("VIBARR_LIDARR_URL" in warning for warning in warnings)
    assert any("VIBARR_LIDARR_API_KEY" in warning for warning in warnings)


def test_startup_warnings_mention_an_empty_ui_password() -> None:
    def mentions(environ: dict[str, str]) -> bool:
        warnings = startup_warnings(load_settings(environ))
        return any("VIBARR_UI_PASSWORD" in warning for warning in warnings)

    assert mentions({})
    assert not mentions({"VIBARR_UI_PASSWORD": "ui-pass"})


def test_privilege_drop_is_noop_when_not_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    assert cli.drop_privileges(1000, 1000) is False


def test_redaction_filter_removes_secret_from_the_record() -> None:
    secret = "s3cr3t-api-value"
    record = logging.LogRecord(
        "vibarr.test", logging.INFO, __file__, 1, "key is %s", (secret,), None
    )
    RedactionFilter([secret]).filter(record)
    assert secret not in record.getMessage()
    assert REDACTED in record.getMessage()


def test_json_formatter_records_job_id_and_role() -> None:
    record = logging.LogRecord("vibarr.test", logging.INFO, __file__, 1, "hello", (), None)
    with job_context("42"):
        payload = json.loads(JsonFormatter().format(record))
    assert payload["message"] == "hello"
    assert payload["job_id"] == "42"
    assert payload["role"] in {"cli", "api", "worker"}
    assert payload["level"] == "INFO"
    assert payload["ts"].endswith("Z")


def test_json_formatter_redacts_extras_and_the_traceback() -> None:
    secret = 'pa"ss\\word'
    try:
        raise RuntimeError(f"upstream said {secret}")
    except RuntimeError:
        record = logging.LogRecord(
            "vibarr.test", logging.ERROR, __file__, 1, "failed", (), sys.exc_info()
        )
    record.__dict__.update(
        error=f"bad {secret}",
        nested={"urls": [f"http://x.test/?key={secret}"]},
        path=Path(f"/config/{secret}"),
        count=3,
    )
    payload = json.loads(JsonFormatter([secret]).format(record))
    assert payload["error"] == f"bad {REDACTED}"
    assert payload["nested"] == {"urls": [f"http://x.test/?key={REDACTED}"]}
    assert payload["path"] == f"/config/{REDACTED}"
    assert payload["count"] == 3
    assert secret not in payload["exc_info"]
    assert f"upstream said {REDACTED}" in payload["exc_info"]


def test_redact_handles_a_secret_that_contains_another() -> None:
    assert redact("key=abcdef", ["abc", "abcdef"]) == f"key={REDACTED}"


def test_configured_handler_redacts_a_logged_exception() -> None:
    secret = "s3cr3t-api-value"
    root = logging.getLogger()
    httpx_logger = logging.getLogger("httpx")
    saved = (list(root.handlers), root.level, httpx_logger.level)
    stream = io.StringIO()
    try:
        configure_logging(load_settings({"VIBARR_API_KEY": secret}), stream=stream)
        try:
            raise RuntimeError(f"upstream said {secret}")
        except RuntimeError as exc:
            logging.getLogger("vibarr.test").exception("call failed", extra={"error": str(exc)})
    finally:
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])
        httpx_logger.setLevel(saved[2])
    assert "call failed" in stream.getvalue()
    assert secret not in stream.getvalue()


def _record_chown(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int, int, bool]]:
    calls: list[tuple[str, int, int, bool]] = []

    def fake_chown(path: str, uid: int, gid: int, *, follow_symlinks: bool = True) -> None:
        calls.append((str(path), uid, gid, follow_symlinks))

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "chown", fake_chown)
    return calls


def test_chown_config_dir_never_follows_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path.resolve() / "config"
    (config / "tools").mkdir(parents=True)
    (config / "vibarr.db").write_bytes(b"")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_bytes(b"")
    (config / "dir-link").symlink_to(outside)
    (config / "dangling").symlink_to(tmp_path / "missing")

    calls = _record_chown(monkeypatch)
    assert cli.chown_config_dir(config, 1000, 1001) is True
    names = ("tools", "vibarr.db", "dir-link", "dangling")
    assert {call[0] for call in calls} == {str(config), *(str(config / name) for name in names)}
    assert {call[1:] for call in calls} == {(1000, 1001, False)}


def test_chown_config_dir_resolves_a_symlinked_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path.resolve() / "real"
    real.mkdir()
    link = tmp_path / "config"
    link.symlink_to(real)

    calls = _record_chown(monkeypatch)
    assert cli.chown_config_dir(link, 1000, 1001) is True
    assert calls == [(str(real), 1000, 1001, False)]


def test_require_track_match_defaults_on_and_parses() -> None:
    assert load_settings({}).require_track_match is True
    off = load_settings({"VIBARR_REQUIRE_TRACK_MATCH": "false"})
    assert off.require_track_match is False
    with pytest.raises(SettingsError):
        load_settings({"VIBARR_REQUIRE_TRACK_MATCH": "maybe"})


def test_parse_field_covers_every_runtime_field() -> None:
    assert len(RUNTIME_FIELDS) == len(set(RUNTIME_FIELDS)) == 24
    for name in RUNTIME_FIELDS:
        default = Settings.model_fields[name].default
        if isinstance(default, bool):
            text = "true" if default else "false"
        elif isinstance(default, tuple):
            text = ", ".join(default)
        else:
            text = str(default)
        errors: list[str] = []
        assert parse_field(errors, name, text) == default, name
        assert errors == [], name


def test_an_empty_runtime_variable_counts_as_not_set() -> None:
    settings = load_settings(
        {
            "VIBARR_CONCURRENCY": "",
            "VIBARR_REQUIRE_TRACK_MATCH": "  ",
            "VIBARR_QUIET_HOURS": "",
            "VIBARR_SWEEP_CRON": "",
        }
    )
    assert settings == Settings()
    assert settings.model_fields_set == set()

    keywords = load_settings({"VIBARR_SCORE_KEYWORDS": ""})
    assert keywords.score_keywords == ()
    assert keywords.model_fields_set == {"score_keywords"}


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({"VIBARR_CONCURRENCY": "9"}, "invalid configuration:\n  VIBARR_CONCURRENCY: must be 1–4"),
        (
            {"VIBARR_PROBE_TITLES": "maybe"},
            "invalid configuration:\n  VIBARR_PROBE_TITLES: must be a boolean (true/false), "
            "got 'maybe'",
        ),
        (
            {"VIBARR_SWEEP_CRON": "daily"},
            "invalid configuration:\n  VIBARR_SWEEP_CRON: must be a 5-field crontab expression "
            "(Wrong number of fields; got 1, expected 5)",
        ),
        (
            {"VIBARR_QUIET_HOURS": "25:00"},
            "invalid configuration:\n  VIBARR_QUIET_HOURS: must be empty or HH:MM-HH:MM, "
            "got '25:00'",
        ),
        (
            {"VIBARR_SCORE_REVIEW_MIN": "90"},
            "VIBARR_SCORE_REVIEW_MIN: must be <= VIBARR_SCORE_AUTO_ACCEPT",
        ),
    ],
)
def test_env_error_messages_are_unchanged(environ: dict[str, str], message: str) -> None:
    with pytest.raises(SettingsError) as excinfo:
        load_settings(environ)
    assert str(excinfo.value) == message
