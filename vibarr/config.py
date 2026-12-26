"""The one environment entry point: every ``VIBARR_*`` setting is loaded and validated here.

``load_settings()`` reads the environment, validates each variable with a clear per-variable
message, and returns a frozen :class:`Settings`.  Malformed values fail fast and *every*
offending variable is listed in the raised :class:`SettingsError`.  Secret values are never
echoed in error messages and are redacted by the logging filter (:mod:`vibarr.log`).

The behaviour settings in :data:`RUNTIME_FIELDS` can be overridden from the database by
:mod:`vibarr.runtime_settings`; a variable that is set still wins.
"""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Final, Literal, get_args
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, ValidationError

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]
ArtistSource = Literal["lidarr", "plex", "both"]
OutputMode = Literal["inline", "global", "symlink"]
PlexRefreshMode = Literal["auto", "never"]
#: NFO sidecar profile: ``kodi`` (Kodi ``<musicvideo>`` NFO, the default), ``plex`` (Kodi
#: ``<movie>`` NFO + Plex local-artwork names for files under the music-videos share) or
#: ``plex-series`` (the Plex NFO Series TV layout for that share: one show folder per artist,
#: ``Season 01``,
#: ``<Artist> - S01E01 - <Song>.mp4`` episodes, ``tvshow.nfo`` + ``<episodedetails>`` NFOs + show
#: and episode artwork).
NfoProfile = Literal["kodi", "plex", "plex-series"]

#: ``VIBARR_YTDLP_PLAYER_CLIENT`` sentinel: the plain argv first, the fallback client on a bot
#: check.  Every other accepted value is passed straight to yt-dlp's ``--extractor-args``.
AUTO_PLAYER_CLIENT: Final[str] = "auto"

#: A yt-dlp ``player_client`` is a lowercase name, optionally a comma-separated list of them.
_PLAYER_CLIENT_RE = re.compile(r"^[a-z0-9][a-z0-9_,.+-]{0,119}$")

DEFAULT_SCORE_KEYWORDS: tuple[str, ...] = (
    "live",
    "lyric",
    "karaoke",
    "cover",
    "remix",
    "sped up",
    "8d",
    "ai",
    "reaction",
    "full album",
    "shorts",
    "teaser",
)

#: Fields whose values are secrets — redacted in logs and never echoed in error messages.
SECRET_FIELD_NAMES: tuple[str, ...] = (
    "api_key",
    "ui_password",
    "lidarr_api_key",
    "plex_token",
    "imvdb_key",
)

_QUIET_HOURS_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$")


MAX_CONCURRENCY: Final[int] = 4

#: Inclusive ``(minimum, maximum, message)`` for every whole-number variable.
INT_RULES: Final[dict[str, tuple[int | None, int | None, str | None]]] = {
    "port": (1, 65535, "must be 1–65535"),
    "puid": (0, None, "must be a non-negative integer"),
    "pgid": (0, None, "must be a non-negative integer"),
    "plex_section_id": (0, None, "must be a non-negative integer"),
    "plex_video_section_id": (0, None, "must be a non-negative integer"),
    "drain_timeout_s": (0, None, "must be a non-negative integer"),
    "concurrency": (1, MAX_CONCURRENCY, f"must be 1–{MAX_CONCURRENCY}"),
    "max_downloads_per_hour": (1, None, "must be >= 1"),
    "max_height": (144, None, "must be >= 144"),
    "backfill_depth": (1, None, "must be >= 1"),
    "duration_tolerance_s": (0, 3600, "must be 0–3600"),
    "score_auto_accept": (0, 100, "must be 0–100"),
    "score_review_min": (0, 100, "must be 0–100"),
    "score_w_source": (0, None, "must be >= 0"),
    "score_w_channel_role": (0, None, "must be >= 0"),
    "score_w_official_marker": (0, None, "must be >= 0"),
    "score_w_duration_5": (0, None, "must be >= 0"),
    "score_w_duration_10": (0, None, "must be >= 0"),
    "score_w_duration_15": (0, None, "must be >= 0"),
    "score_w_release_year": (0, None, "must be >= 0"),
    "score_w_views": (0, None, "must be >= 0"),
    "score_keyword_penalty": (0, None, "must be >= 0"),
    "probe_timeout_s": (1, 60, "must be 1–60"),
    "probe_limit": (1, 100000, "must be 1–100000"),
    "disk_warn_pct": (0, 100, "must be 0–100"),
    "plex_refresh_artist_debounce_s": (0, None, "must be a non-negative integer"),
    "plex_refresh_library_debounce_s": (0, None, "must be a non-negative integer"),
}
BOOL_FIELDS: Final[tuple[str, ...]] = (
    "require_track_match",
    "write_nfo",
    "channel_search",
    "skip_artists_without_tracks",
    "imvdb_enabled",
    "probe_titles",
)
#: Behaviour settings the database may override, in the order the settings page shows them.
RUNTIME_FIELDS: Final[tuple[str, ...]] = (
    "score_auto_accept",
    "score_review_min",
    "score_keywords",
    "score_keyword_penalty",
    "duration_tolerance_s",
    "require_track_match",
    "probe_titles",
    "max_height",
    "max_downloads_per_hour",
    "concurrency",
    "quiet_hours",
    "sweep_cron",
    "disk_warn_pct",
    "backfill_depth",
    "channel_search",
    "skip_artists_without_tracks",
    "score_w_source",
    "score_w_channel_role",
    "score_w_official_marker",
    "score_w_duration_5",
    "score_w_duration_10",
    "score_w_duration_15",
    "score_w_release_year",
    "score_w_views",
)


class SettingsError(ValueError):
    """Raised when one or more ``VIBARR_*`` variables are invalid."""


class Settings(BaseModel):
    """Validated runtime configuration.  Frozen: nothing mutates settings after load."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Service
    port: int = 8484
    puid: int = 1000
    pgid: int = 1000
    db_path: Path = Path("/config/vibarr.db")
    log_level: LogLevel = "INFO"
    timezone: str = "Etc/UTC"
    api_key: str = ""
    ui_password: str = ""
    drain_timeout_s: int = 300

    # Music library sources
    artist_source: ArtistSource = "lidarr"
    lidarr_url: str = ""
    lidarr_api_key: str = ""
    plex_url: str = ""
    plex_token: str = ""
    plex_section_id: int = 0
    #: Optional Music Videos (movie-type) section to refresh after a batch; 0 = off.
    plex_video_section_id: int = 0
    plex_refresh: PlexRefreshMode = "auto"

    # Storage and placement
    music_dir: Path = Path("/music")
    musicvideos_dir: Path = Path("/musicvideos")
    output_mode: OutputMode = "inline"
    write_nfo: bool = True
    #: Sidecar profile for the music-videos share; inline placements always use ``kodi``.
    nfo_profile: NfoProfile = "kodi"
    cookies_file: Path | None = None

    # Download behaviour
    concurrency: int = 2
    max_downloads_per_hour: int = 20
    max_height: int = 1080
    sweep_cron: str = "30 3 * * *"
    quiet_hours: str = ""
    backfill_depth: int = 30
    channel_search: bool = True
    skip_artists_without_tracks: bool = True
    ytdlp_bin: str = "yt-dlp"
    ytdlp_player_client: str = AUTO_PLAYER_CLIENT
    #: Optional external bgutil HTTP PO-token provider base URL; empty disables the bundled plugin.
    pot_provider_url: str = ""
    duration_tolerance_s: int = 25
    #: Keep only videos that match a track Lidarr lists for the artist (v0.9.0).
    require_track_match: bool = True

    # Scoring
    score_auto_accept: int = 80
    score_review_min: int = 50
    score_w_source: int = 40
    score_w_channel_role: int = 20
    score_w_official_marker: int = 15
    score_w_duration_5: int = 20
    score_w_duration_10: int = 12
    score_w_duration_15: int = 5
    score_w_release_year: int = 5
    score_w_views: int = 5
    score_keyword_penalty: int = 40
    score_keywords: tuple[str, ...] = DEFAULT_SCORE_KEYWORDS

    # Content-type screening (v0.8.0)
    probe_titles: bool = True
    probe_timeout_s: int = 5
    probe_limit: int = 500

    # Notifications, disk, optional sources
    notify_url: str = ""
    disk_warn_pct: int = 10
    imvdb_enabled: bool = False
    imvdb_key: str = ""
    imvdb_entity_csv: Path | None = None

    # Plex refresh pacing
    plex_refresh_artist_debounce_s: int = 600
    plex_refresh_library_debounce_s: int = 3600

    @property
    def config_dir(self) -> Path:
        """Directory that holds every piece of mutable state (parent of the database)."""
        return self.db_path.parent

    @property
    def staging_dir(self) -> Path:
        """Staging area for in-flight downloads, inside the music-videos tree."""
        return self.musicvideos_dir / ".staging"

    @property
    def archive_path(self) -> Path:
        """yt-dlp download archive (dedupe across restarts)."""
        return self.config_dir / "download_archive.txt"

    @property
    def ytdlp_resolved(self) -> Path | None:
        """Resolved yt-dlp binary: ``<config>/tools/bin/yt-dlp`` first, then ``PATH``."""
        bundled = self.config_dir / "tools" / "bin" / "yt-dlp"
        if bundled.is_file():
            return bundled
        found = shutil.which(self.ytdlp_bin)
        return Path(found) if found is not None else None

    def secret_values(self) -> tuple[str, ...]:
        """Non-empty secret values, for the logging redaction filter."""
        values: list[str] = []
        for name in SECRET_FIELD_NAMES:
            value = getattr(self, name)
            if isinstance(value, str) and value:
                values.append(value)
        return tuple(values)


def _format_error(field: str, message: str) -> str:
    return f"VIBARR_{field.upper()}: {message}"


def _literal_values(literal: object) -> tuple[str, ...]:
    return tuple(str(value) for value in get_args(literal))


def _parse_int(
    errors: list[str],
    field: str,
    raw: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
    label: str | None = None,
) -> int | None:
    try:
        value = int(raw.strip())
    except ValueError:
        errors.append(_format_error(field, f"must be an integer, got {raw.strip()!r}"))
        return None
    if minimum is not None and value < minimum:
        errors.append(_format_error(field, label or f"must be >= {minimum}"))
        return None
    if maximum is not None and value > maximum:
        errors.append(_format_error(field, label or f"must be <= {maximum}"))
        return None
    return value


def _parse_bool(errors: list[str], field: str, raw: str) -> bool | None:
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    errors.append(_format_error(field, f"must be a boolean (true/false), got {raw.strip()!r}"))
    return None


def _parse_path(errors: list[str], field: str, raw: str, *, optional: bool = False) -> Path | None:
    value = raw.strip()
    if not value:
        if optional:
            return None
        errors.append(_format_error(field, "must not be empty"))
        return None
    path = Path(value)
    if not path.is_absolute():
        errors.append(_format_error(field, f"must be an absolute path, got {value!r}"))
        return None
    return path


def _parse_literal(errors: list[str], field: str, raw: str, allowed: tuple[str, ...]) -> str | None:
    value = raw.strip()
    if value not in allowed:
        errors.append(_format_error(field, f"must be one of {', '.join(allowed)}, got {value!r}"))
        return None
    return value


def _parse_url(errors: list[str], field: str, raw: str) -> str | None:
    value = raw.strip()
    if not value:
        return ""
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        errors.append(_format_error(field, f"must be an http(s) URL, got {value!r}"))
        return None
    return value


def _parse_csv(raw: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _parse_player_client(errors: list[str], raw: str) -> str | None:
    """Validate a yt-dlp ``player_client`` value (``auto`` or a lowercase client name)."""
    value = raw.strip()
    if not _PLAYER_CLIENT_RE.match(value):
        errors.append(
            _format_error(
                "ytdlp_player_client",
                "must be 'auto' or a yt-dlp player_client name (lowercase, e.g. tv_embedded), "
                f"got {value!r}",
            )
        )
        return None
    return value


def _parse_timezone(errors: list[str], raw: str) -> str | None:
    value = raw.strip()
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        errors.append(_format_error("timezone", f"must be an IANA timezone name, got {value!r}"))
        return None
    return value


def _parse_cron(errors: list[str], raw: str) -> str | None:
    value = raw.strip()
    try:
        from apscheduler.triggers.cron import CronTrigger

        CronTrigger.from_crontab(value)
    except (ValueError, TypeError) as exc:
        errors.append(_format_error("sweep_cron", f"must be a 5-field crontab expression ({exc})"))
        return None
    return value


def _parse_quiet_hours(errors: list[str], raw: str) -> str | None:
    value = raw.strip()
    if value and not _QUIET_HOURS_RE.match(value):
        errors.append(_format_error("quiet_hours", f"must be empty or HH:MM-HH:MM, got {value!r}"))
        return None
    return value


def parse_field(errors: list[str], field: str, raw: str) -> object:
    """Validate one number, switch, schedule or keyword list; ``None`` means an error was added.

    The environment and the settings page both use this, so they accept the same values.
    """
    if field in INT_RULES:
        minimum, maximum, label = INT_RULES[field]
        return _parse_int(errors, field, raw, minimum=minimum, maximum=maximum, label=label)
    if field in BOOL_FIELDS:
        return _parse_bool(errors, field, raw)
    if field == "sweep_cron":
        return _parse_cron(errors, raw)
    if field == "quiet_hours":
        return _parse_quiet_hours(errors, raw)
    if field == "score_keywords":
        return _parse_csv(raw)
    raise KeyError(field)


def cross_field_errors(settings: Settings) -> list[str]:
    """Rules that involve two settings."""
    if settings.score_review_min > settings.score_auto_accept:
        return [_format_error("score_review_min", "must be <= VIBARR_SCORE_AUTO_ACCEPT")]
    return []


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Load and validate every ``VIBARR_*`` variable.

    When ``environ`` is ``None`` the process environment is used; tests pass an explicit
    mapping to stay deterministic.  Raises :class:`SettingsError` listing every offending
    variable.  Secret values are never included in the message.
    """
    env: Mapping[str, str] = os.environ if environ is None else environ
    errors: list[str] = []
    values: dict[str, object] = {}

    def read(field: str) -> str | None:
        raw = env.get(f"VIBARR_{field.upper()}")
        # An emptied form field hands the setting to the settings page.  An empty keyword
        # list is a value of its own: "no keywords".
        emptiable = field in RUNTIME_FIELDS and field != "score_keywords"
        if raw is not None and emptiable and not raw.strip():
            return None
        return raw

    text_fields = (
        "api_key",
        "ui_password",
        "lidarr_url",
        "lidarr_api_key",
        "plex_url",
        "plex_token",
        "notify_url",
        "imvdb_key",
        "ytdlp_bin",
    )
    for field in text_fields:
        raw_value = read(field)
        if raw_value is not None:
            values[field] = raw_value

    for field in (*INT_RULES, *BOOL_FIELDS, "sweep_cron", "quiet_hours", "score_keywords"):
        raw_value = read(field)
        if raw_value is None:
            continue
        parsed = parse_field(errors, field, raw_value)
        if parsed is not None:
            values[field] = parsed

    raw_value = read("log_level")
    if raw_value is not None:
        parsed_level = _parse_literal(errors, "log_level", raw_value, _literal_values(LogLevel))
        if parsed_level is not None:
            values["log_level"] = parsed_level

    raw_value = read("artist_source")
    if raw_value is not None:
        parsed_source = _parse_literal(
            errors, "artist_source", raw_value, _literal_values(ArtistSource)
        )
        if parsed_source is not None:
            values["artist_source"] = parsed_source

    raw_value = read("output_mode")
    if raw_value is not None:
        parsed_mode = _parse_literal(errors, "output_mode", raw_value, _literal_values(OutputMode))
        if parsed_mode is not None:
            values["output_mode"] = parsed_mode

    raw_value = read("plex_refresh")
    if raw_value is not None:
        parsed_refresh = _parse_literal(
            errors, "plex_refresh", raw_value, _literal_values(PlexRefreshMode)
        )
        if parsed_refresh is not None:
            values["plex_refresh"] = parsed_refresh

    raw_value = read("nfo_profile")
    if raw_value is not None:
        parsed_profile = _parse_literal(
            errors, "nfo_profile", raw_value, _literal_values(NfoProfile)
        )
        if parsed_profile is not None:
            values["nfo_profile"] = parsed_profile

    raw_value = read("db_path")
    if raw_value is not None:
        parsed_path = _parse_path(errors, "db_path", raw_value)
        if parsed_path is not None:
            if parsed_path.name in {"", ".", ".."}:
                errors.append(_format_error("db_path", "must point at a database file"))
            else:
                values["db_path"] = parsed_path

    for field in ("music_dir", "musicvideos_dir"):
        raw_value = read(field)
        if raw_value is None:
            continue
        parsed_dir = _parse_path(errors, field, raw_value)
        if parsed_dir is not None:
            values[field] = parsed_dir

    for field in ("cookies_file", "imvdb_entity_csv"):
        raw_value = read(field)
        if raw_value is None:
            continue
        parsed_optional = _parse_path(errors, field, raw_value, optional=True)
        if parsed_optional is not None:
            values[field] = parsed_optional

    raw_value = read("lidarr_url")
    if raw_value is not None:
        parsed_lidarr = _parse_url(errors, "lidarr_url", raw_value)
        if parsed_lidarr is not None:
            values["lidarr_url"] = parsed_lidarr

    raw_value = read("plex_url")
    if raw_value is not None:
        parsed_plex = _parse_url(errors, "plex_url", raw_value)
        if parsed_plex is not None:
            values["plex_url"] = parsed_plex

    raw_value = read("notify_url")
    if raw_value is not None:
        parsed_notify = _parse_url(errors, "notify_url", raw_value)
        if parsed_notify is not None:
            values["notify_url"] = parsed_notify

    raw_value = read("timezone")
    if raw_value is not None:
        parsed_tz = _parse_timezone(errors, raw_value)
        if parsed_tz is not None:
            values["timezone"] = parsed_tz

    raw_value = read("ytdlp_player_client")
    if raw_value is not None:
        parsed_client = _parse_player_client(errors, raw_value)
        if parsed_client is not None:
            values["ytdlp_player_client"] = parsed_client

    raw_value = read("pot_provider_url")
    if raw_value is not None:
        parsed_pot = _parse_url(errors, "pot_provider_url", raw_value)
        if parsed_pot is not None:
            values["pot_provider_url"] = parsed_pot.rstrip("/")

    if errors:
        raise SettingsError("invalid configuration:\n  " + "\n  ".join(errors))

    try:
        settings = Settings.model_validate(values)
    except ValidationError as exc:
        problems = []
        for error in exc.errors():
            field = ".".join(str(part) for part in error["loc"]) or "settings"
            problems.append(_format_error(field, str(error["msg"])))
        raise SettingsError("invalid configuration:\n  " + "\n  ".join(problems)) from exc

    if problems := cross_field_errors(settings):
        raise SettingsError(problems[0])
    return settings


def startup_warnings(settings: Settings) -> tuple[str, ...]:
    """Cross-field checks that are logged at startup rather than fatal.

    Missing integration settings must not stop the service from starting: ``/api/health`` is
    the container healthcheck and the image ships without any environment.  The dependent
    features (artist import, Plex refresh, notifications) report the same problem when used.
    """
    warnings: list[str] = []
    if settings.artist_source in {"lidarr", "both"}:
        if not settings.lidarr_url:
            warnings.append(
                "VIBARR_LIDARR_URL: required when VIBARR_ARTIST_SOURCE is lidarr or both"
            )
        if not settings.lidarr_api_key:
            warnings.append(
                "VIBARR_LIDARR_API_KEY: required when VIBARR_ARTIST_SOURCE is lidarr or both"
            )
    if settings.artist_source in {"plex", "both"} or settings.plex_refresh == "auto":
        if not settings.plex_url:
            warnings.append(
                "VIBARR_PLEX_URL: required for the plex artist source and VIBARR_PLEX_REFRESH=auto"
            )
        if not settings.plex_token:
            warnings.append(
                "VIBARR_PLEX_TOKEN: required for the plex artist source and "
                "VIBARR_PLEX_REFRESH=auto"
            )
    if settings.imvdb_enabled and not settings.imvdb_key:
        warnings.append("VIBARR_IMVDB_KEY: required when VIBARR_IMVDB_ENABLED is true")
    if not settings.ui_password:
        warnings.append(
            "VIBARR_UI_PASSWORD: empty, so anyone who can reach this port can use the web UI"
        )
    return tuple(warnings)
