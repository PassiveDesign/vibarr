# Changelog

All notable changes to Vibarr. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versioning follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.1] — 2026-12-10

### Fixed

- A download that hits YouTube's "confirm you're not a bot" page can now succeed without cookies. With
  `VIBARR_YTDLP_PLAYER_CLIENT=auto` (the default) the first attempt is byte-for-byte the v0.1.0 argv; only when
  it classifies as `bot_check` is the job retried **once** with
  `--extractor-args youtube:player_client=tv_embedded`, which answered with no credentials on a live egress and
  still exposed H.264 up to 1080p plus AAC — so the fallback costs no quality. A pinned client
  (`VIBARR_YTDLP_PLAYER_CLIENT=tv_embedded` or any other yt-dlp `player_client` name) is never overridden, and
  a second bot check still fails the job as `bot_check`.
- Documented in `docs/operations.md` (§2), `docs/troubleshooting.md`, `docs/DECISIONS.md` (§25), the README
  configuration table, `.env.example` and the Unraid template.
- Field note added after release testing: on a normal consumer connection the fallback is the exception, not the
  rule — YouTube refused every video tested but one. Cookies should be treated as required; the README, the
  operations guide and the Unraid template now say so.

## [0.1.0] — 2026-12-10

First release. One container that turns the artists in a Lidarr library into Plex-ready music videos.

### M0 — skeleton

- FastAPI service with a JSON-logging foundation (every line carries a `job_id`; secrets are redacted).
- One environment entry point: every `VIBARR_*` variable validated at startup, invalid values fail fast and
  name every offending variable.
- SQLite with the full schema and a forward-only, idempotent migration runner; WAL, foreign keys, busy timeout.
- Multi-stage image (Python 3.12 + static ffmpeg/ffprobe), in-process privilege drop to
  `VIBARR_PUID:VIBARR_PGID`, `/api/health` for the container healthcheck.
- CI: lint, type, tests, a public-repo hygiene job and an image build; GHCR publishing on `main` and on tags.
- MIT licence, public repository.

### M1 — artist import and channel resolution

- Lidarr artist/track import (read-only) that keeps only tracks with a file, plus an optional Plex artist source.
- Channel resolution in three stages — Lidarr links, MusicBrainz URL relationships, identity-checked search — with
  per-artist overrides that always win and persist.
- Artist grid UI, channel approve/override actions, `/api/stats`, and the job worker with retries and backoff.
- Path-parity guard: a track whose path is outside `VIBARR_MUSIC_DIR` is reported instead of misnamed.

### M2 — discovery, scoring and review

- YouTube Music discovery through the two-step `get_artist → get_playlist` chain, with view counts joined back
  from the artist shelf and normalised from `"358M"`-style strings.
- Optional IMVDb source (off by default), channel enumeration and a rate-limited search fallback.
- Pure, reproducible scoring: source, channel role, official marker, duration band, release year, views median,
  keyword penalties, with a full `signals_json` breakdown on every candidate.
- Track matching with a confidence score; anything uncertain stays `unlinked` rather than guessed.
- Review queue UI and API (approve, reject, relink) with a committed, hand-scored fixture set asserting ≥ 90 %
  precision on auto-accepted picks.

### M3 — download engine, naming, NFO

- Exact yt-dlp invocation (AVC/AAC ≤ 1080p, MP4, faststart, archive, thumbnail, description) with per-download
  version recording.
- Staging area, guaranteed `moov`-before-`mdat` (own box parser + lossless remux), `.part` + atomic rename for
  every file, orphaned-part cleanup on start, resumable downloads across a restart.
- Plex-legal naming: inline (`<exact track prefix> - <song>-<token>.mp4`), global, and symlink, with the
  200-character cap and the six content-type tokens.
- Kodi-style NFO, artwork and embedded tags; a `file_placed` audit row carrying every naming input.
- Queue API and UI: pause/resume, retry granting exactly one more attempt, cancel, quiet hours, hourly cap,
  two-slot concurrency, SIGTERM drain. Second run reports `0 new, 0 changed`.
- Failure classification (`geo_blocked`, `members_only`, `removed`, `age_gated`, `bot_check`, `no_stream`).

### M4 — Plex refresh, dry run, notifications, metrics, packaging

- Plex exposure: partial scan by artist directory plus the item metadata refresh — which the live probe showed
  is a `PUT` (`GET` answers 404 on current servers) — with a two-level debounce (artist / library-wide), a
  cached artist listing that tolerates Plex's untitled `local://` stubs, audit rows and a UI banner on failure.
- Dry-run page and API: the exact target filename and absolute path for every pending video in every mode,
  produced by the same code the writer uses.
- Four notifications (batch finished, first failure per artist, bot check, disk below threshold), ntfy-compatible,
  debounced, off by default, secrets never included.
- `/metrics` with real counters: videos and candidates by status, downloads and failures by class, queue depth,
  Plex refresh totals, jobs by state, last successful sweep.
- Unraid template (`unraid/vibarr.xml`), deployment docs, icon, and a README that takes a stranger from an empty
  host to videos in Plex.
- `docs/`: Plex integration, operations, troubleshooting, decisions.

[0.1.0]: https://github.com/passivedesign/vibarr/releases/tag/v0.1.0
[0.1.1]: https://github.com/passivedesign/vibarr/releases/tag/v0.1.1
