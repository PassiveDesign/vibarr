"""Channel resolution: URL normalisation, seed order, overrides and approval.

Seeding order (plan §0.8), each step cached by the ``artist_channel`` row it writes and
overridable by the operator:

1. Lidarr ``links[]`` entries named ``youtube``.  ``/channel/UC…`` and
   ``music.youtube.com/channel/UC…`` parse straight to the canonical id; ``/@handle``,
   ``/user/<name>`` and legacy vanity paths need one yt-dlp lookup.  Role ``official``.
2. MusicBrainz ``url-rels`` for the artist's MBID — only when step 1 produced nothing.
   Role ``official``; the stored row *is* the cache, so the lookup never repeats.
3. Search fallback (``VIBARR_CHANNEL_SEARCH``): yt-dlp ``ytsearch20`` results.  Identity is
   strict (plan §0.8): the normalised channel title must equal the artist name or carry it
   followed by exactly the ``topic`` / ``vevo`` suffix token — a channel that merely shares a
   prefix (``Air`` vs ``Airbag - Topic``, ``Flo`` vs ``FlobotsVEVO``) is a different artist.
   Exact name is ``official``; ``<artist>VEVO`` is ``vevo``; ``<artist> - Topic`` is ``topic``;
   a word-boundary hit with any other tail is ``inferred`` with ``approved_by = NULL`` and
   stays untrusted until a human approves it.

An operator override (``source='override'``) wins over every seed: when one exists, the
artist is not seeded again.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, cast
from urllib.parse import urlsplit

from vibarr.adapters.base import AdapterError, sleep_seconds
from vibarr.adapters.lidarr import LidarrLink
from vibarr.adapters.musicbrainz import MusicBrainzAdapter
from vibarr.config import Settings
from vibarr.matching import norm
from vibarr.models import Artist, ArtistChannel, ChannelRole, ChannelSource

logger = logging.getLogger("vibarr.channels")

#: Canonical YouTube channel id.
UC_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")

#: First path segments that are never a channel identifier.
_RESERVED_SEGMENTS = frozenset(
    {
        "watch",
        "playlist",
        "results",
        "feed",
        "shorts",
        "embed",
        "v",
        "redirect",
        "attribution_link",
        "channel",
        "user",
        "c",
        "hashtag",
    }
)

_YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"})


@dataclass(frozen=True, slots=True)
class YouTubeTarget:
    """A normalised YouTube URL: either a canonical id or a URL that needs a probe."""

    raw: str
    channel_id: str | None
    probe_url: str | None


@dataclass(frozen=True, slots=True)
class ChannelHit:
    """One channel-search result."""

    channel_id: str
    channel_name: str


@dataclass(frozen=True, slots=True)
class ProbeResolution:
    """Outcome of one handle/user/vanity lookup.

    ``completed`` is True only when yt-dlp ran to completion, so a ``channel_id`` of
    ``None`` is a proven miss.  A timeout, non-zero exit, bot wall or disabled probe is
    *not* a proven miss and must never be cached as one.
    """

    channel_id: str | None
    completed: bool


class ChannelProbe(Protocol):
    """The two yt-dlp lookups channel resolution needs (injectable for tests)."""

    def resolve(self, url: str) -> ProbeResolution:
        """Resolve a handle/user/vanity URL to a canonical ``UC…`` id, with completeness."""
        ...

    def search(self, query: str) -> tuple[ChannelHit, ...]:
        """Run a capped YouTube channel search."""
        ...


def canonical_channel_url(channel_id: str) -> str:
    """The canonical watchable URL for a channel id."""
    return f"https://www.youtube.com/channel/{channel_id}"


def parse_youtube_target(url: str) -> YouTubeTarget | None:
    """Parse a YouTube URL (or a bare ``UC…`` id) into a canonical id or a probe target."""
    raw = url.strip()
    if not raw:
        return None
    if UC_RE.match(raw):
        return YouTubeTarget(raw=raw, channel_id=raw, probe_url=None)
    if "://" not in raw:
        raw = "https://" + raw
    parts = urlsplit(raw)
    if (parts.hostname or "").lower() not in _YOUTUBE_HOSTS:
        return None
    segments = [segment for segment in parts.path.split("/") if segment]
    if not segments:
        return None
    head = segments[0]
    if head == "channel":
        if len(segments) > 1 and UC_RE.match(segments[1]):
            return YouTubeTarget(raw=url, channel_id=segments[1], probe_url=None)
        return None
    if head in {"user", "c"}:
        if len(segments) < 2:
            return None
        return YouTubeTarget(
            raw=url,
            channel_id=None,
            probe_url=f"https://www.youtube.com/{head}/{segments[1]}",
        )
    if head.startswith("@"):
        return YouTubeTarget(raw=url, channel_id=None, probe_url=f"https://www.youtube.com/{head}")
    if len(segments) == 1 and head.lower() not in _RESERVED_SEGMENTS:
        # Legacy vanity path: youtube.com/<name>.
        return YouTubeTarget(raw=url, channel_id=None, probe_url=f"https://www.youtube.com/{head}")
    return None


#: Suffix token → role for a **trusted** channel title that carries the artist name (§0.8).
_SUFFIX_ROLES: dict[str, ChannelRole] = {"topic": "topic", "vevo": "vevo"}


def classify_hit(artist_name: str, channel_name: str) -> ChannelRole | None:
    """Role for a search hit, or ``None`` when it is not this artist's channel.

    The identity rule is plan §0.8's: the normalised channel title must be the artist name
    itself, or the artist name followed by exactly one trusted suffix token (``topic`` /
    ``vevo`` — attached as in ``<artist>VEVO`` or separated as in ``<artist> - Topic``).
    A bare prefix is *not* identity: ``Air`` must not claim ``Airbag - Topic`` and ``Flo``
    must not claim ``FlobotsVEVO``.  A word-boundary hit with any other tail stays
    untrusted (``inferred``, human approval required); everything else is not this artist.
    """
    artist_key = norm(artist_name)
    hit_key = norm(channel_name)
    if not artist_key or not hit_key:
        return None
    if hit_key == artist_key:
        return "official"
    if not hit_key.startswith(artist_key):
        return None
    residue = hit_key[len(artist_key) :]
    # "<artist>VEVO" hugs the name; every other suffix is separated by norm's space.
    if residue in _SUFFIX_ROLES:
        return _SUFFIX_ROLES[residue]
    if not residue.startswith(" "):
        # Prefix collision: a different artist whose name merely starts with this one.
        return None
    tail = residue.strip()
    if tail in _SUFFIX_ROLES:
        return _SUFFIX_ROLES[tail]
    # Carries the artist name as whole words but no trusted suffix: a candidate only.
    return "inferred"


#: Markers yt-dlp prints when YouTube demands a signed-in session.
_BOT_WALL_MARKERS = (
    "sign in to confirm",
    "not a bot",
    "confirm you're not a bot",
    "confirm you\u2019re not a bot",
    "http error 429",
)


def _is_bot_wall(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _BOT_WALL_MARKERS)


class YtDlpChannelProbe:
    """Channel lookups through the managed yt-dlp binary.

    Every call is a subprocess with a hard timeout and at most ``attempts`` tries.  Two
    fail-fast rules stop a systemic outage from turning one sweep into an hour of retries:
    a recognised bot-wall stops retrying immediately, and ``max_consecutive_failures``
    consecutive failed calls disable the probe for the rest of the run (logged once).
    """

    def __init__(
        self,
        binary: Path | None,
        *,
        timeout_s: float = 20.0,
        attempts: int = 2,
        max_consecutive_failures: int = 3,
        runner: Callable[[list[str], float], tuple[int, str, str]] | None = None,
    ) -> None:
        self._binary = binary
        self._timeout_s = timeout_s
        self._attempts = max(1, attempts)
        self._max_consecutive_failures = max(1, max_consecutive_failures)
        self._consecutive_failures = 0
        self._blocked = False
        self._runner = runner if runner is not None else _run_subprocess

    @property
    def blocked(self) -> bool:
        """True once the probe disabled itself for this run."""
        return self._blocked

    def resolve(self, url: str) -> ProbeResolution:
        """Canonical ``UC…`` id for a handle/user/vanity URL, with completeness."""
        output, completed = self._run(["--simulate", "--print", "%(channel_id)s", url])
        if output is None:
            return ProbeResolution(channel_id=None, completed=False)
        channel_id = output.strip().splitlines()[0].strip() if output.strip() else ""
        if UC_RE.match(channel_id):
            return ProbeResolution(channel_id=channel_id, completed=True)
        # Exit 0 without a channel id: yt-dlp answered, the URL has no channel.
        return ProbeResolution(channel_id=None, completed=True)

    def search(self, query: str) -> tuple[ChannelHit, ...]:
        """Channel search results for ``query`` (ids and names)."""
        output, _completed = self._run(
            [
                "--flat-playlist",
                "--print",
                "%(channel_id)s|%(channel)s",
                f"ytsearch20:{query}",
            ]
        )
        if output is None:
            return ()
        hits: list[ChannelHit] = []
        seen: set[str] = set()
        for line in output.splitlines():
            left, _, right = line.partition("|")
            channel_id = left.strip()
            channel_name = right.strip()
            if not UC_RE.match(channel_id) or not channel_name or channel_id in seen:
                continue
            seen.add(channel_id)
            hits.append(ChannelHit(channel_id=channel_id, channel_name=channel_name))
        return tuple(hits)

    def _run(self, arguments: list[str]) -> tuple[str | None, bool]:
        """Run yt-dlp; ``(stdout, completed)`` — ``completed`` only for a clean exit 0.

        Exit 0 with empty output is a real answer (yt-dlp ran, there is no channel).  A
        timeout, a non-zero exit or a disabled probe is *not*: callers must not treat its
        ``(None, False)`` as proof that the URL has no channel.
        """
        if self._binary is None:
            logger.warning(
                "yt-dlp is unavailable; channel probe skipped",
                extra={"event": "channel_probe_unavailable"},
            )
            return None, False
        if self._blocked:
            return None, False
        argv = [str(self._binary), *arguments]
        for attempt in range(1, self._attempts + 1):
            code, stdout, stderr = self._runner(argv, self._timeout_s)
            if code == 0:
                self._consecutive_failures = 0
                return stdout, True
            reason = stderr.strip().splitlines()[0][:160] if stderr.strip() else ""
            logger.warning(
                "channel probe attempt failed",
                extra={
                    "event": "channel_probe_failed",
                    "attempt": attempt,
                    "returncode": code,
                    "stderr_head": reason,
                },
            )
            if _is_bot_wall(stderr):
                self._blocked = True
                logger.warning(
                    "yt-dlp refused by YouTube; channel probe disabled for this run",
                    extra={"event": "channel_probe_blocked", "reason": reason},
                )
                return None, False
            if attempt < self._attempts:
                sleep_seconds(float(min(2 ** (attempt - 1), 4)))
        self._consecutive_failures += 1
        if self._consecutive_failures >= self._max_consecutive_failures:
            self._blocked = True
            logger.warning(
                "channel probe disabled after repeated failures",
                extra={
                    "event": "channel_probe_blocked",
                    "consecutive_failures": self._consecutive_failures,
                },
            )
        return None, False


def _run_subprocess(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 1, "", f"timeout after {timeout_s:.0f}s"
    except (OSError, subprocess.SubprocessError):
        return 1, "", "subprocess failed"
    return completed.returncode, completed.stdout, completed.stderr


#: ``setting`` key holding the persistent url → channel-id resolution cache.
LINK_CACHE_KEY = "channel_link_cache"


class LinkResolveCache:
    """Persistent ``url → channel id`` cache backed by the ``setting`` table.

    Only answers the probe actually produced are stored: a resolved id, or a *completed*
    probe's proven miss (exit 0, no channel).  A bot wall, timeout, non-zero exit or an
    unavailable binary is not an answer and is deliberately left uncached so the link is
    retried on the next run.  Deleting the ``setting`` row clears the cache and retries
    every link.
    """

    def __init__(self, entries: dict[str, str | None] | None = None) -> None:
        self._entries: dict[str, str | None] = dict(entries or {})
        self._dirty = False

    @classmethod
    def load(cls, conn: sqlite3.Connection) -> LinkResolveCache:
        """Read the cache; a missing or malformed row yields an empty cache."""
        row = conn.execute(
            "SELECT value_json FROM setting WHERE key = ?", (LINK_CACHE_KEY,)
        ).fetchone()
        if row is None:
            return cls()
        try:
            decoded: object = json.loads(str(row["value_json"]))
        except ValueError:
            return cls()
        if not isinstance(decoded, dict):
            return cls()
        entries: dict[str, str | None] = {}
        for key, value in decoded.items():
            if isinstance(key, str) and (value is None or isinstance(value, str)):
                entries[key] = value
        return cls(entries)

    def get(self, url: str) -> tuple[bool, str | None]:
        """``(cached, channel_id)`` — ``(False, None)`` when the URL was never probed."""
        if url in self._entries:
            return True, self._entries[url]
        return False, None

    def put(self, url: str, channel_id: str | None) -> None:
        """Record a hit or a miss."""
        if url not in self._entries or self._entries[url] != channel_id:
            self._entries[url] = channel_id
            self._dirty = True

    @property
    def size(self) -> int:
        """Number of cached resolutions."""
        return len(self._entries)

    def save(self, conn: sqlite3.Connection) -> None:
        """Persist the cache when it changed."""
        if not self._dirty:
            return
        payload = json.dumps(self._entries, ensure_ascii=False, sort_keys=True)
        now = _now()
        conn.execute(
            "INSERT INTO setting (key, value_json, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, "
            "updated_at = excluded.updated_at",
            (LINK_CACHE_KEY, payload, now),
        )
        self._dirty = False


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def list_channels(conn: sqlite3.Connection, artist_id: int) -> tuple[ArtistChannel, ...]:
    """Every channel row for ``artist_id``, oldest first."""
    rows = conn.execute(
        "SELECT id, artist_id, channel_id, url, role, verified, source, approved_by, added_at "
        "FROM artist_channel WHERE artist_id = ? ORDER BY id",
        (artist_id,),
    ).fetchall()
    return tuple(
        ArtistChannel(
            id=int(row["id"]),
            artist_id=int(row["artist_id"]),
            channel_id=str(row["channel_id"]),
            url=str(row["url"]) if row["url"] is not None else None,
            role=cast(ChannelRole, row["role"]),
            verified=int(row["verified"]),
            source=cast(ChannelSource, row["source"]),
            approved_by=str(row["approved_by"]) if row["approved_by"] is not None else None,
            added_at=str(row["added_at"]),
        )
        for row in rows
    )


def has_override(conn: sqlite3.Connection, artist_id: int) -> bool:
    """True when the operator has overridden this artist's channels."""
    row = conn.execute(
        "SELECT 1 FROM artist_channel WHERE artist_id = ? AND source = 'override' LIMIT 1",
        (artist_id,),
    ).fetchone()
    return row is not None


def verified_channel_count(conn: sqlite3.Connection, artist_id: int) -> int:
    """Rows a human/trusted seed accepted: verified and not ``inferred``."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM artist_channel "
        "WHERE artist_id = ? AND verified = 1 AND role != 'inferred'",
        (artist_id,),
    ).fetchone()
    return int(row["n"]) if row is not None else 0


def add_channel(
    conn: sqlite3.Connection,
    *,
    artist_id: int,
    channel_id: str,
    role: ChannelRole,
    source: ChannelSource,
    verified: bool,
    approved_by: str | None,
    url: str | None = None,
) -> None:
    """Insert a channel row, or merge into the existing ``(artist_id, channel_id)`` row.

    An override always replaces the row's role/source/approval.  A seed never downgrades an
    override and never clears a human approval.
    """
    if not UC_RE.match(channel_id):
        raise AdapterError("invalid_channel_id", channel_id)
    existing = conn.execute(
        "SELECT id, role, source, verified, approved_by, url FROM artist_channel "
        "WHERE artist_id = ? AND channel_id = ?",
        (artist_id, channel_id),
    ).fetchone()
    now = _now()
    if existing is None:
        conn.execute(
            "INSERT INTO artist_channel "
            "(artist_id, channel_id, url, role, verified, source, approved_by, added_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                artist_id,
                channel_id,
                url or canonical_channel_url(channel_id),
                role,
                int(verified),
                source,
                approved_by,
                now,
            ),
        )
        return
    if source == "override":
        conn.execute(
            "UPDATE artist_channel SET url = ?, role = ?, verified = 1, source = 'override', "
            "approved_by = ? WHERE id = ?",
            (url or canonical_channel_url(channel_id), role, approved_by or "user", existing["id"]),
        )
        return
    if existing["source"] == "override":
        return
    merged_verified = max(int(existing["verified"]), int(verified))
    merged_approved = existing["approved_by"] or approved_by
    conn.execute(
        "UPDATE artist_channel SET verified = ?, approved_by = ?, url = COALESCE(url, ?) "
        "WHERE id = ?",
        (
            merged_verified,
            merged_approved,
            url or canonical_channel_url(channel_id),
            existing["id"],
        ),
    )


def approve_channel(conn: sqlite3.Connection, artist_id: int, channel_id: str) -> bool:
    """Human approval of a seeded (typically ``inferred``) channel; True when a row changed."""
    cursor = conn.execute(
        "UPDATE artist_channel SET approved_by = 'user', verified = 1 "
        "WHERE artist_id = ? AND channel_id = ?",
        (artist_id, channel_id),
    )
    return cursor.rowcount > 0


@dataclass(frozen=True, slots=True)
class SeedResult:
    """What seeding one artist produced."""

    artist_id: int
    added: tuple[str, ...]
    verified: int
    inferred: int
    skipped_override: bool


def seed_artist(
    settings: Settings,
    conn: sqlite3.Connection,
    artist: Artist,
    *,
    links: Sequence[LidarrLink] = (),
    mb_adapter: MusicBrainzAdapter | None = None,
    probe: ChannelProbe | None = None,
    link_cache: LinkResolveCache | None = None,
) -> SeedResult:
    """Run the three-step seed order for one artist; overrides short-circuit it."""
    if artist.id is None:
        raise ValueError("artist must be persisted before channels are seeded")
    artist_id = artist.id
    if has_override(conn, artist_id):
        return SeedResult(artist_id, (), 0, 0, True)

    before = {row.channel_id for row in list_channels(conn, artist_id)}

    # Step 1 — Lidarr links named "youtube".
    for link in links:
        if link.name.strip().lower() != "youtube":
            continue
        target = parse_youtube_target(link.url)
        if target is None:
            continue
        channel_id = target.channel_id
        if channel_id is None and target.probe_url is not None:
            cached, cached_id = (False, None)
            if link_cache is not None:
                cached, cached_id = link_cache.get(target.probe_url)
            if cached:
                channel_id = cached_id
            elif probe is not None:
                resolution = probe.resolve(target.probe_url)
                channel_id = resolution.channel_id
                # Only a probe that ran to completion is an answer.  Caching a timeout, a
                # non-zero exit or a disabled probe would hide the link from every future
                # run; those stay uncached and are retried.
                if link_cache is not None and resolution.completed:
                    link_cache.put(target.probe_url, channel_id)
        if channel_id is None:
            logger.info(
                "lidarr youtube link needs a handle lookup and none resolved",
                extra={"event": "channel_unresolved_link", "artist_id": artist_id},
            )
            continue
        add_channel(
            conn,
            artist_id=artist_id,
            channel_id=channel_id,
            role="official",
            source="lidarr_links",
            verified=True,
            approved_by="auto",
            url=canonical_channel_url(channel_id),
        )

    # Step 2 — MusicBrainz url-rels, only when step 1 seeded nothing.
    if verified_channel_count(conn, artist_id) == 0 and artist.mbid and mb_adapter is not None:
        try:
            urls = mb_adapter.youtube_urls(artist.mbid)
        except AdapterError as exc:
            logger.warning(
                "musicbrainz lookup failed",
                extra={
                    "event": "musicbrainz_error",
                    "artist_id": artist_id,
                    "error_class": exc.error_class,
                },
            )
            urls = ()
        for url in urls:
            target = parse_youtube_target(url)
            if target is None or target.channel_id is None:
                continue
            add_channel(
                conn,
                artist_id=artist_id,
                channel_id=target.channel_id,
                role="official",
                source="musicbrainz",
                verified=True,
                approved_by="auto",
                url=canonical_channel_url(target.channel_id),
            )

    # Step 3 — search fallback for artists no trusted step could resolve.
    if (
        verified_channel_count(conn, artist_id) == 0
        and settings.channel_search
        and probe is not None
    ):
        for query in (f"{artist.name} official", f"{artist.name} - Topic"):
            for hit in probe.search(query):
                role = classify_hit(artist.name, hit.channel_name)
                if role is None:
                    continue
                trusted = role in {"vevo", "topic", "official"}
                add_channel(
                    conn,
                    artist_id=artist_id,
                    channel_id=hit.channel_id,
                    role=role,
                    source="search",
                    verified=trusted,
                    approved_by="auto" if trusted else None,
                    url=canonical_channel_url(hit.channel_id),
                )
                if trusted:
                    break
            if verified_channel_count(conn, artist_id) > 0:
                break

    rows = list_channels(conn, artist_id)
    added = tuple(row.channel_id for row in rows if row.channel_id not in before)
    verified = sum(1 for row in rows if row.verified == 1 and row.role != "inferred")
    inferred = sum(1 for row in rows if row.role == "inferred")
    return SeedResult(artist_id, added, verified, inferred, False)


@dataclass(frozen=True, slots=True)
class ResolutionReport:
    """Coverage over every stored artist — the basis of the ≥ 80 % acceptance figure."""

    total: int
    resolved: int
    inferred_only: int
    unresolved: int
    channels_added: int

    @property
    def ratio(self) -> float:
        """Resolved / total, 0.0 when nothing is connected."""
        return self.resolved / self.total if self.total else 0.0

    def as_dict(self) -> dict[str, object]:
        """JSON-ready shape for the CLI and the handoff."""
        return {
            "total_artists": self.total,
            "resolved_verified": self.resolved,
            "inferred_only": self.inferred_only,
            "unresolved": self.unresolved,
            "channels_added": self.channels_added,
            "ratio": round(self.ratio, 4),
        }


def resolve_all(
    settings: Settings,
    conn: sqlite3.Connection,
    *,
    links_by_artist: Mapping[int, Sequence[LidarrLink]] | None = None,
    mb_adapter: MusicBrainzAdapter | None = None,
    probe: ChannelProbe | None = None,
) -> ResolutionReport:
    """Seed channels for every stored artist and report verified coverage."""
    rows = conn.execute(
        "SELECT id, name, mbid, lidarr_artist_id, monitored, enabled, has_track_files "
        "FROM artist ORDER BY name"
    ).fetchall()
    links = links_by_artist or {}
    link_cache = LinkResolveCache.load(conn)
    total = 0
    resolved = 0
    inferred_only = 0
    unresolved = 0
    added_total = 0

    for row in rows:
        artist = Artist(
            id=int(row["id"]),
            name=str(row["name"]),
            mbid=str(row["mbid"]) if row["mbid"] is not None else None,
            lidarr_artist_id=(
                int(row["lidarr_artist_id"]) if row["lidarr_artist_id"] is not None else None
            ),
            monitored=int(row["monitored"]),
            enabled=int(row["enabled"]),
            has_track_files=int(row["has_track_files"]),
        )
        result = seed_artist(
            settings,
            conn,
            artist,
            links=links.get(artist.lidarr_artist_id, ()) if artist.lidarr_artist_id else (),
            mb_adapter=mb_adapter,
            probe=probe,
            link_cache=link_cache,
        )
        added_total += len(result.added)
        total += 1
        verified = verified_channel_count(conn, artist.id or 0)
        if verified > 0:
            resolved += 1
        else:
            inferred = conn.execute(
                "SELECT COUNT(*) AS n FROM artist_channel "
                "WHERE artist_id = ? AND role = 'inferred'",
                (artist.id,),
            ).fetchone()
            has_inferred = inferred is not None and int(inferred["n"]) > 0
            if has_inferred:
                inferred_only += 1
            else:
                unresolved += 1

    link_cache.save(conn)
    report = ResolutionReport(
        total=total,
        resolved=resolved,
        inferred_only=inferred_only,
        unresolved=unresolved,
        channels_added=added_total,
    )
    logger.info(
        "channel resolution finished",
        extra={"event": "channels_resolved", **report.as_dict()},
    )
    return report


def build_probe(settings: Settings) -> YtDlpChannelProbe:
    """The managed-binary channel probe for this process."""
    return YtDlpChannelProbe(settings.ytdlp_resolved)


def links_index(links_by_id: dict[int, tuple[LidarrLink, ...]]) -> dict[int, Sequence[LidarrLink]]:
    """Identity helper documenting the ``artist.lidarr_artist_id`` → links mapping."""
    return dict(links_by_id)
