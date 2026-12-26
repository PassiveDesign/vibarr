"""Behaviour settings that can be changed while the service runs (VIBARR-18 M2).

The order of precedence is: a set ``VIBARR_*`` variable, then a value saved in the ``setting``
table under ``config.<name>``, then the default.  Both sources are validated by the parsers in
:mod:`vibarr.config`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Final, Literal

from vibarr import db, storage, track_rule
from vibarr.config import (
    BOOL_FIELDS,
    INT_RULES,
    RUNTIME_FIELDS,
    Settings,
    cross_field_errors,
    parse_field,
)

logger = logging.getLogger("vibarr.settings")

KEY_PREFIX: Final[str] = "config."
RULE: Final[str] = "require_track_match"
_THRESHOLDS: Final[tuple[str, ...]] = ("score_review_min", "score_auto_accept")
Status = Literal["saved", "invalid", "stale", "confirm"]


@dataclass(frozen=True, slots=True)
class Spec:
    """What the page and the API say about one setting."""

    label: str
    group: str
    help: str
    applies: str


_REVIEW: Final[str] = "Review and matching"
_DOWNLOADS: Final[str] = "Downloads"
_DISCOVERY: Final[str] = "Discovery"
ADVANCED_GROUP: Final[str] = "Advanced: score points"

_SCORED: Final[str] = "for videos scored from now on"
_RULE_APPLIES: Final[str] = "at the next discovery, download or Lidarr sync"
_NEXT_DOWNLOAD: Final[str] = "from the next download"
_NEXT_DISCOVERY: Final[str] = "at the next discovery"


def _points(label: str, help_text: str) -> Spec:
    return Spec(label, ADVANCED_GROUP, help_text, _SCORED)


SPECS: Final[dict[str, Spec]] = {
    "score_auto_accept": Spec(
        "Auto-accept score",
        _REVIEW,
        "Score (0–100) from which an official video is accepted without review. Videos already "
        "waiting for review stay there.",
        _SCORED,
    ),
    "score_review_min": Spec(
        "Review floor score",
        _REVIEW,
        "Score (0–100) below which a video is rejected instead of being queued for review.",
        _SCORED,
    ),
    "score_keywords": Spec(
        "Penalty keywords",
        _REVIEW,
        "Comma-separated words that cost points when a video title contains them.",
        _SCORED,
    ),
    "score_keyword_penalty": Spec(
        "Keyword penalty",
        _REVIEW,
        "Points taken off a video whose title contains a penalty keyword.",
        _SCORED,
    ),
    "duration_tolerance_s": Spec(
        "Duration tolerance",
        _REVIEW,
        "Largest difference in seconds between a video and a track for the two to match.",
        _RULE_APPLIES,
    ),
    RULE: Spec(
        "Require track match",
        _REVIEW,
        "Keep only videos that match a track Lidarr lists. Downloaded videos that match none "
        "are deleted after the next complete Lidarr sync.",
        _RULE_APPLIES,
    ),
    "probe_titles": Spec(
        "Check real titles",
        _REVIEW,
        "Check the real YouTube title before a video is accepted without review.",
        _SCORED,
    ),
    "max_height": Spec(
        "Maximum resolution",
        _DOWNLOADS,
        "Highest video resolution to download, in lines (1080 = Full HD). Vibarr downloads "
        "H.264, which YouTube rarely offers above 1080.",
        _NEXT_DOWNLOAD,
    ),
    "max_downloads_per_hour": Spec(
        "Downloads per hour",
        _DOWNLOADS,
        "Most downloads Vibarr completes in any rolling hour.",
        _NEXT_DOWNLOAD,
    ),
    "concurrency": Spec(
        "Parallel downloads",
        _DOWNLOADS,
        "Number of downloads that run at the same time.",
        _NEXT_DOWNLOAD,
    ),
    "quiet_hours": Spec(
        "Quiet hours",
        _DOWNLOADS,
        "No downloads start in this window, HH:MM-HH:MM. Empty = off.",
        _NEXT_DOWNLOAD,
    ),
    "sweep_cron": Spec(
        "Sweep schedule",
        _DOWNLOADS,
        "When approved videos are queued, as five crontab fields.",
        "at once",
    ),
    "disk_warn_pct": Spec(
        "Low-disk warning",
        _DOWNLOADS,
        "A notification is sent when less than this percentage of the disk is free.",
        "at the next check",
    ),
    "backfill_depth": Spec(
        "Backfill depth",
        _DISCOVERY,
        "Number of videos looked at per artist in one discovery.",
        _NEXT_DISCOVERY,
    ),
    "channel_search": Spec(
        "Search for channels",
        _DISCOVERY,
        "Search YouTube for the channel of an artist who has no trusted link.",
        "at the next channel search",
    ),
    "skip_artists_without_tracks": Spec(
        "Skip artists without tracks",
        _DISCOVERY,
        "In inline mode, leave out artists who have no track files.",
        "at the next Lidarr sync",
    ),
    "score_w_source": _points("Source points", "Points for a video from a trusted source."),
    "score_w_channel_role": _points(
        "Channel points", "Points for a video from an official channel."
    ),
    "score_w_official_marker": _points(
        "Official marker points", "Points for a title that says it is official."
    ),
    "score_w_duration_5": _points(
        "Duration within 5 s points", "Points when the length is within 5 seconds of the track."
    ),
    "score_w_duration_10": _points(
        "Duration within 10 s points", "Points when the length is within 10 seconds of the track."
    ),
    "score_w_duration_15": _points(
        "Duration within 15 s points", "Points when the length is within 15 seconds of the track."
    ),
    "score_w_release_year": _points(
        "Release year points", "Points when the video was published in the album's year."
    ),
    "score_w_views": _points(
        "View count points", "Points for a video with more views than the artist's median."
    ),
}


def env_name(name: str) -> str:
    return f"VIBARR_{name.upper()}"


def to_text(value: object) -> str:
    """The form/environment spelling of a value; ``parse_field`` reads it back."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value)
    return str(value)


def _message(error: str) -> str:
    """A ``config`` error without its ``VIBARR_X: `` prefix."""
    return error.split(": ", 1)[1]


def _parse(name: str, raw: object) -> tuple[object, str | None]:
    if isinstance(raw, (list, tuple)) and name != "score_keywords":
        return None, "must be a single value"
    errors: list[str] = []
    value = parse_field(errors, name, to_text(raw))
    return value, (_message(errors[0]) if errors else None)


def _plain(value: object) -> object:
    return list(value) if isinstance(value, tuple) else value


@dataclass(frozen=True, slots=True)
class _Loaded:
    settings: Settings
    saved: dict[str, object]
    problems: tuple[str, ...]


def _locked(base: Settings) -> frozenset[str]:
    """Settings fixed by the environment."""
    return frozenset(RUNTIME_FIELDS) & base.model_fields_set


def _build(base: Settings, saved: Mapping[str, object]) -> Settings:
    values: dict[str, object] = {name: getattr(base, name) for name in base.model_fields_set}
    locked = _locked(base)
    values.update({name: value for name, value in saved.items() if name not in locked})
    return Settings.model_validate(values)


def _load(base: Settings, conn: sqlite3.Connection) -> _Loaded:
    """Defaults, then saved values, then the environment.  A bad row never stops the service."""
    rows = {
        str(row["key"]): str(row["value_json"])
        for row in conn.execute(
            "SELECT key, value_json FROM setting WHERE key LIKE 'config.%'"
        ).fetchall()
    }
    saved: dict[str, object] = {}
    problems: list[str] = []
    for name in RUNTIME_FIELDS:
        raw = rows.get(KEY_PREFIX + name)
        if raw is None:
            continue
        try:
            decoded: object = json.loads(raw)
        except ValueError:
            decoded = None
        value, problem = (None, "is unreadable") if decoded is None else _parse(name, decoded)
        if problem is None:
            saved[name] = value
            continue
        problems.append(f"{name}: {problem}")
        if name == RULE:
            # Falling back to the default (on) would start deleting files.
            saved[name] = False
    settings = _build(base, saved)
    if cross_field_errors(settings):
        problems.append("score_review_min and score_auto_accept: the saved values conflict")
        # A value hidden by a variable takes no part in the conflict, so it stays saved.
        for name in _THRESHOLDS:
            if name not in _locked(base):
                saved.pop(name, None)
        settings = _build(base, saved)
    return _Loaded(settings, saved, tuple(problems))


def effective_settings(base: Settings) -> Settings:
    """``base`` with the saved values applied, for CLI commands.

    Only a missing database or table means "nothing saved".  Any other error propagates: a
    locked database must not turn a saved "off" back into the default "on".
    """
    if not base.db_path.is_file():
        return base
    conn = db.connect(base.db_path)
    try:
        table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'setting'"
        ).fetchone()
        return base if table is None else _load(base, conn).settings
    finally:
        conn.close()


@dataclass(frozen=True, slots=True)
class Change:
    """The result of one request to change settings."""

    status: Status
    settings: Settings
    changed: dict[str, tuple[object, object]] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    removal: track_rule.RulePreview | None = None
    token: str = ""


def _can_remove(old: Settings, new: Settings) -> bool:
    """True when the track-match rule becomes stricter, so a sync may delete more files."""
    return new.require_track_match and (
        not old.require_track_match or new.duration_tolerance_s < old.duration_tolerance_s
    )


def _token(changed: Mapping[str, tuple[object, object]], removal: track_rule.RulePreview) -> str:
    """Ties a confirmation to the new values and to the exact list that was shown."""
    content = [
        sorted((name, to_text(new)) for name, (_, new) in changed.items()),
        [(item.video_id, item.file) for item in removal.deletes],
        [item.video_id for item in removal.rejects],
    ]
    return hashlib.sha256(json.dumps(content).encode("utf-8")).hexdigest()


class SettingsStore:
    """The settings in force: the environment first, then saved values, then defaults."""

    def __init__(self, base: Settings, conn: sqlite3.Connection) -> None:
        self._base = base
        self._locked = _locked(base)
        self._lock = threading.Lock()
        self._listeners: list[Callable[[Settings], None]] = []
        if (
            RULE in self._locked
            and not base.require_track_match
            and db.read_setting(conn, KEY_PREFIX + RULE) is not False
        ):
            # Remember "off", so removing the variable cannot silently start deleting files.
            db.write_setting(conn, KEY_PREFIX + RULE, False)
        self._loaded = _load(base, conn)
        for problem in self._loaded.problems:
            logger.warning(
                "a saved setting is ignored",
                extra={"event": "saved_setting_ignored", "problem": problem},
            )

    def current(self) -> Settings:
        return self._loaded.settings

    def subscribe(self, listener: Callable[[Settings], None]) -> None:
        """Call ``listener`` with the new settings after every saved change."""
        self._listeners.append(listener)

    @property
    def problems(self) -> tuple[str, ...]:
        """Saved values that are ignored, and why."""
        return self._loaded.problems

    def _source(self, loaded: _Loaded, name: str) -> str:
        if name in self._locked:
            return "environment"
        return "saved" if name in loaded.saved else "default"

    @property
    def version(self) -> str:
        """Changes whenever a value or where it comes from changes."""
        loaded = self._loaded
        content = [
            [name, to_text(getattr(loaded.settings, name)), self._source(loaded, name)]
            for name in RUNTIME_FIELDS
        ]
        return hashlib.sha256(json.dumps(content).encode("utf-8")).hexdigest()

    def describe(self) -> list[dict[str, object]]:
        """One entry per setting, in page order."""
        loaded = self._loaded
        entries: list[dict[str, object]] = []
        for name in RUNTIME_FIELDS:
            spec = SPECS[name]
            default = Settings.model_fields[name].default
            minimum, maximum, _ = INT_RULES.get(name, (None, None, None))
            if name in BOOL_FIELDS:
                kind = "boolean"
            elif name in INT_RULES:
                kind = "integer"
            else:
                kind = "list" if isinstance(default, tuple) else "string"
            source = self._source(loaded, name)
            unused = loaded.saved.get(name) if source == "environment" else None
            entries.append(
                {
                    "name": name,
                    "label": spec.label,
                    "group": spec.group,
                    "help": spec.help,
                    "type": kind,
                    "minimum": minimum,
                    "maximum": maximum,
                    "value": _plain(getattr(loaded.settings, name)),
                    "default": _plain(default),
                    "source": source,
                    "env_var": env_name(name),
                    "editable": source != "environment",
                    "applies": spec.applies,
                    "restart_required": False,
                    "saved_unused": _plain(unused),
                }
            )
        return entries

    def apply(
        self,
        conn: sqlite3.Connection,
        changes: Mapping[str, object],
        *,
        actor: str,
        confirm: str | None = None,
        seen: str | None = None,
    ) -> Change:
        """Validate and save all changes or none.  ``None`` as a value means "use the default".

        ``confirm`` must be the token of a previous ``confirm`` answer when files may be removed.
        ``seen`` is the version the user was looking at; a different one saves nothing.
        """
        with self._lock:
            old = self._loaded
            if seen is not None and seen != self.version:
                return Change("stale", old.settings)
            saved, errors = self._merge(changes)
            if errors:
                return Change("invalid", old.settings, errors=errors)
            new = _build(self._base, saved)
            if problems := cross_field_errors(new):
                return Change(
                    "invalid", old.settings, errors={"score_review_min": _message(problems[0])}
                )
            changed = {
                name: (getattr(old.settings, name), getattr(new, name))
                for name in RUNTIME_FIELDS
                if getattr(old.settings, name) != getattr(new, name)
            }
            removal = track_rule.preview_rule(new, conn) if _can_remove(old.settings, new) else None
            token = _token(changed, removal) if removal is not None else ""
            change = Change("saved", new, changed=changed, removal=removal, token=token)
            if removal is not None and confirm != token:
                return replace(change, status="confirm")
            self._write(conn, saved, change, actor)
            self._loaded = _Loaded(new, saved, ())
            for listener in self._listeners:
                listener(new)
            return change

    def _merge(self, changes: Mapping[str, object]) -> tuple[dict[str, object], dict[str, str]]:
        """The saved values as they would be after ``changes``, and what is wrong with them."""
        saved = dict(self._loaded.saved)
        errors: dict[str, str] = {}
        for name, raw in changes.items():
            if name not in RUNTIME_FIELDS:
                errors[name] = "unknown setting"
            elif name in self._locked:
                errors[name] = f"set by {env_name(name)}; change it there and restart"
            elif raw is None:
                saved.pop(name, None)
            else:
                value, problem = _parse(name, raw)
                if problem is not None:
                    errors[name] = problem
                elif value != getattr(self._loaded.settings, name):
                    # Only real changes: saving a whole form must not pin the defaults.
                    saved[name] = value
        return saved, errors

    def _write(
        self, conn: sqlite3.Connection, saved: Mapping[str, object], change: Change, actor: str
    ) -> None:
        old = self._loaded
        with db.transaction(conn):
            for name in RUNTIME_FIELDS:
                if name not in saved:
                    conn.execute("DELETE FROM setting WHERE key = ?", (KEY_PREFIX + name,))
                elif old.problems or name not in old.saved or old.saved[name] != saved[name]:
                    db.write_setting(conn, KEY_PREFIX + name, saved[name])
            if change.changed:
                removal = change.removal
                storage.record_event(
                    conn,
                    kind="settings_changed",
                    artist_id=None,
                    video_id=None,
                    payload={
                        "actor": actor,
                        "changes": {
                            name: {"old": before, "new": after}
                            for name, (before, after) in change.changed.items()
                        },
                        "files_to_delete": len(removal.deletes) if removal else 0,
                        "videos_to_reject": len(removal.rejects) if removal else 0,
                    },
                )
        if change.changed:
            logger.info(
                "settings changed",
                extra={
                    "event": "settings_changed",
                    "actor": actor,
                    "settings": sorted(change.changed),
                },
            )
