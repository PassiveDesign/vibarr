# Build brief — Vibarr (`vibarr`)

> Public repository from the first commit. Nothing in this file — or in any file the build produces — may contain
> host names, IP addresses, share paths, tokens, or library statistics from the operator's environment. Those live
> in the untracked `.env` and `LOCAL-ENV.md` beside this brief and never enter git.

## Role and mission

Build a self-hosted service, shipped as a single Docker container, that subscribes to **artists** the way Lidarr
does and archives their **official music videos from YouTube** into a layout Plex indexes as music videos with
per-song metadata.

Think: **TubeArchivist's model** (subscribe → discover → download → own the metadata → expose to Plex via a
scanner/agent) crossed with **Lidarr's artist-first subscription** — the music library is the source of truth for
which artists exist; the service follows those artists, not a hand-maintained channel list.

Repo: `github.com/passivedesign/vibarr`, **public**, MIT licence (`LICENSE` from the first commit).
Image: `ghcr.io/passivedesign/vibarr:latest`, public package. Container name: `vibarr` — repo, image, container,
appdata directory and Unraid template all share the one name, all lowercase.

Scope of this unit: **M0–M4 = v0.1.0**. M5 is designed here but out of scope until M4 passes.

## Integration contracts (verified against vendor docs and live APIs)

| Contract | Detail |
|---|---|
| Lidarr API | `/api/v1`, `X-Api-Key`. Artists: `id`, `artistName`, `sortName`, `foreignArtistId` (MusicBrainz MBID), `overview`, `links[] {name,url}`, `statistics`, `monitored`. Tracks: `id`, `albumId`, `title`, `duration` (**milliseconds**), `foreignRecordingId` (MBID), `absoluteTrackNumber` |
| Lidarr link seeding | `links[]` entries named `youtube` resolve to `/channel/UC…`, `/user/…`, `/@handle` or `music.youtube.com/channel/UC…` — normalise all four into a channel ID. Coverage is high but never total |
| Path parity | The service must see the music library at the same path Lidarr reports in `trackFile.path` (`/music/Artist/Album/file.flac`), or inline naming cannot be computed. Mount the Lidarr root at the same point |
| Lidarr rename scheme | Default template is `Artist - Album - NN - Title.ext`; inline video names must reuse the **exact** existing filename, never re-derive it |
| Plex inline music video | `Music/Artist_Name/Album_Name/Track_Filename - Descriptive_Name-Video_Type.ext`, same directory as the track, prefix identical to the track filename. This is the only way a video attaches to a track |
| Plex artist video | `Music/Artist_Name/Album_Name/Descriptive_Name-Video_Type.ext`, in a directory that holds at least one track by that artist |
| Plex global folder | Server → Extras → *Global music video path*: `GlobalFolder/Artist_Name/Artist_Name(optional) - Descriptive_Name-Video_Type.ext` |
| Plex type tokens | `-video`, `-live`, `-lyrics`, `-concert`, `-interview`, `-behindthescenes`; omitting defaults to `-video`. Write the token explicitly |
| Plex refresh | New local videos are only picked up after a refresh of the corresponding artist — a library scan alone is not enough. Do both |
| Plex legacy plugins | Scanner + agent bundles are **Python 2.7**, need *Settings → Library → Show legacy agents during library setup*, and can break on upgrades. v1 must be fully useful without them |
| Unraid convention | Lowercase container names; templates carry `net.unraid.docker.managed=dockerman` plus `webui`/`icon` labels; version and autostart must work in the Docker tab |
| Direct-play target | Apple TV, iOS and Android TV clients: H.264 + AAC in MP4 with `+faststart`. No AV1/VP9/Opus, no MKV |
| YouTube discovery | YT Music innertube artist "Videos" shelf types: `MUSIC_VIDEO_TYPE_OMV` (official), `UGC`, `ATV` (audio). IMVDb API v1 (`IMVDB-APP-KEY`, `?include=sources`) maps official videos to a canonical YouTube id |

## Operator environment (untracked — never commit)

The concrete host, ports, credentials, library paths, Plex section key and existing Plex libraries are described in
`LOCAL-ENV.md`, with values in `.env`. Read them before verifying; never copy them into the tree, tests, fixtures,
docs, commit messages, issue text, or logs. Verification runs against that environment, but the artefact must work
for any operator who supplies their own `.env`.

## What "done" means (the demo)

Against the operator environment, on three artists that exist in the connected Lidarr instance:

1. `curl` the API and see the artists, their videos, and per-video `video_id`, `track_match`, `confidence`, `status`.
2. `ls` shows Plex-legal filenames for the configured mode, e.g.
   `Artist - Album - 01 - Title - Title-video.mp4` (inline) or `Artist - Title-video.mp4` (global).
3. Plex shows the video attached to the artist with correct title/album/year, and it direct-plays (h264/aac,
   faststart) on the client.
4. A second run downloads nothing and reports "0 new, 0 changed".
5. Unraid installs it from the template; a restart mid-queue resumes.
6. `pytest` green — scoring and matching tests run offline on committed fixtures.
7. `git ls-files` contains no `.env`, no `LOCAL-ENV.md`, and a grep for private IP ranges, home directories and
   operator identifiers (listed in `LOCAL-ENV.md`) finds nothing.

## Hard problems — solve these deliberately

### 1. Channel resolution (artist → YouTube channel)

Seeding order, cached and overridable per artist in the UI:

1. Lidarr `links[]` where `name == "youtube"`; normalise `/channel/UC…`, `/user/…`, `/@handle`,
   `music.youtube.com/channel/UC…` to a canonical channel ID.
2. MusicBrainz `ws/2/artist/{mbid}?inc=url-rels` for `youtube`/`youtube music` relations (descriptive UA,
   1 req/s, cached indefinitely).
3. Search fallback: `ytsearch` for `<artist> official` and `<artist> - Topic`, then verify identity (handle match,
   own catalogue present, verified badge, or the label-supplied VEVO channel). Flagged `channel_source: inferred`
   and requires one human approval before its videos are trusted.

Never assume one channel: `artist_channel(artist_id, channel_id, url, role, verified, added_at)`,
`role ∈ {official, vevo, topic, label, inferred}`.

### 2. Official-video identification (the precision core)

Prefer catalogue-shaped sources over free-text search:

- **Primary — YouTube Music artist browse** (innertube / `ytmusicapi`): `MUSIC_VIDEO_TYPE_OMV` is the strongest
  available signal and arrives with song/album metadata.
- **Secondary — IMVDb** (API v1, `?include=sources`) for the canonical YouTube id plus director/year credits.
  Search endpoints are currently unavailable, so use artist endpoints; v1 is slated for retirement — keep it
  behind an adapter.
- **Tertiary — channel enumeration** via `yt-dlp --flat-playlist` over the Videos tab, preferring an official
  "Music Videos" playlist when the channel has one.
- **Last resort — search**, always score-gated and reviewed before download.

Score 0–100 with explainable weights stored per row:

| Signal | Weight |
|---|---|
| OMV type / IMVDb source match | +40 |
| Channel role official, vevo, label | +20 (`topic` = audio-only → reject) |
| Official markers in title (`Official Music Video`, `Official Video`, `Clip officiel`, `MV`) | +15 |
| Duration within ±5 s / ±10 s / ±15 s of track | +20 / +12 / +5; hard reject beyond ±25 s unless `extended` |
| Published near album release year | +5 |
| Views relative to artist median | +5 |
| `live`, `lyric`, `karaoke`, `cover`, `remix`, `sped up`, `8D`, `AI`, `reaction`, `full album`, `shorts`, `teaser` | −40 each (configurable) |

Auto-accept ≥ 80, review 50–79, discard < 50. Store `confidence`, `signals_json`,
`decision ∈ {auto, approved, rejected}`; log rejected candidates with scores.

### 3. Video ↔ track matching (the metadata core)

1. `norm(artist)` + `norm(title)` against Lidarr `track.title` (strip remaster/feat/punctuation/case/diacritics;
   keep `title_variants`).
2. Duration within the ±25 s ceiling (videos carry intros).
3. YT Music album/year cross-check against `album.title` / `releaseDate`.
4. Multiple versions → closest duration wins, record `version_note`.

Unmatched videos still download, marked `unlinked` with a "link to track" action. **Never guess silently** — a
wrong `-video` name attaches the video to the wrong song.

### 4. Storage layout and Plex visibility

Three modes, one shared manifest:

1. `inline` (default): `<music>/Artist/Album/<exact track filename> - <Descriptive>-video.mp4`. Requires a track
   match and write access to the music share. Never touch audio files.
2. `global`: `<musicvideos>/<Artist>/<Artist> - <Song>-video.mp4`; operator points Plex's global path at the same
   share. Works without a track file.
3. `symlink`: video stored once under `<musicvideos>`, symlink dropped into the album directory using inline
   naming. Verify Plex follows symlinks before recommending it.

Ship **`nfo` mode** as well: Kodi-style musicvideo `.nfo` + `poster.jpg` / `<name>-thumb.jpg` / `fanart.jpg`
(portable to Jellyfin/Kodi, and legacy scanners read it).

Sanitisation is one shared function: strip `/ : * ? " < > |`, collapse whitespace, cap at 200 chars, preserve the
exact original track filename before the ` - <Descriptive>` separator, and always emit an explicit Plex type
token mapped 1:1 from the app's content types.

### 5. Plex exposure

**v1 — filesystem + refresh.** Per completed batch, with `X-Plex-Token`:
`GET /library/sections/{id}/refresh?path=<artist dir>`, then find the artist `ratingKey` via
`/library/sections/{id}/all?type=8` and call `GET /library/metadata/{ratingKey}/refresh`. Debounce: one per artist
per 10 min, one library-wide per hour. Failures surface in the UI. Config: `PLEX_URL`, `PLEX_TOKEN`,
`PLEX_SECTION_ID`, `PLEX_REFRESH=auto|never`.

**v2 — scanner + agent bundle** (M5), modelled on `tubearchivist/tubearchivist-plex`: `Scanners/…/<scanner>.py`
plus an agent bundle with `Contents/Code/__init__.py`. Ours: `Vibarr-Agent.bundle`, identifier
`com.passivedesign.agents.vibarr`, scanner `Vibarr Music Videos`. **TA-plex is GPL-3.0 — study it for patterns,
reimplement; never copy its code into this MIT repo.** The API does the work: `/api/plex/videos?artist=<slug>`
returns pre-shaped fields in one call; the agent degrades to existing metadata when the service is down.

## Functional scope

**Artist sources** (`ARTIST_SOURCE=lidarr|plex|both`):
- Lidarr `/api/v1/artist` + `/api/v1/track?artistId=`, refreshed every 6 h; honour `monitored`; skip artists with
  no track files by default (nothing to attach to in inline mode).
- Plex `/library/sections/{id}/all?type=8&includeGuids=1`; map `plex://artist` → MBID via `Guid`, fall back to
  name matching. Read-only.

**Per-artist controls**: enabled, channel overrides, content types (`music_video` on; `live`/`lyric`/
`behindthescenes` off), quality cap, max videos, "only videos with a matched track", backfill depth.

**Download engine**: yt-dlp as a managed subprocess (pinned version, upgrade command, version recorded per
download).
- `bv*[vcodec^=avc1][height<=1080]+ba[acodec^=mp4a]/b[ext=mp4]`, `--merge-output-format mp4`, faststart, AAC 2.0
  preferred, no SponsorBlock, no subtitles, embed thumbnail, keep `.info.json` and `.description`.
- Two concurrent downloads; jittered exponential backoff; classified failures (`geo_blocked`, `members_only`,
  `removed`, `age_gated`, `bot_check`, `no_stream`) with per-class counts. `bot_check` tells the operator to mount
  `cookies.txt` (read-only, never logged, never baked into the image).
- Idempotent on `youtube_video_id` plus an archive file. Deletion opt-in, only inside directories the tool
  created, every removal logged.

**Pacing**: nightly sweep (default 03:30), per-artist "check now", rolling `MAX_DOWNLOADS_PER_HOUR`, quiet hours,
global pause — all visible in the UI.

**Metadata written**: song title (not the raw upload title), artist, album, album artist, year, track number,
label, director (IMVDb), release date, cleaned summary, genres, provenance (`source_url`, `video_id`, `channel`,
`downloaded_at`, `quality`) — to `.nfo`, embedded via `mutagen`, served as JSON.

## Data model (SQLite, WAL)

`artist`, `artist_channel`, `track_ref` (cached id/album/title/duration_ms/filename/path), `video`
(video_id PK, artist_id, title, song_title, album, year, duration_s, published_at, channel_id, uploader,
thumb_url, description, status, score, signals_json, decision, path, size_bytes, quality, error_class,
created_at, updated_at), `candidate`, `job` (queue with attempts/state/next_attempt_at/log_path), `setting`,
`event`. No Elasticsearch, no Redis, no Postgres; one file under `/config`.

## API + UI

REST + `X-Api-Key`, single-user UI auth (config password or reverse-proxy basic auth — no user system):
`/api/health`, `/api/stats`, `/api/artists`, `GET/POST /api/artists/{id}/channels`, `POST /api/artists/{id}/sync`,
`/api/videos`, `POST /api/videos/{id}/{approve|reject|relink}`, `/api/queue` + pause/retry/cancel,
`/api/plex/videos`, `POST /api/plex/refresh`, `/metrics`.

UI: artist grid with found/downloaded/unlinked/failed counts; review queue showing candidates with scores and
thumbnails; video table; job log tail; settings; and a dry-run page printing exact target filenames and paths.

Notifications: batch finished, first failure per artist, bot-check detected, disk below threshold — webhook or
ntfy-compatible URL from config. Those four only.

## Packaging

- Multi-stage `python:3.12-slim` + `ffmpeg` + pinned `yt-dlp`; non-root; `HEALTHCHECK` on `/api/health`;
  `SIGTERM` drains the queue; read-only root filesystem with all state under `/config`; image < 400 MB.
- Volumes: `/config`, `/music` (r/w for inline, r/o acceptable for global), `/musicvideos`, optional `/cookies`.
- Every setting as an env var prefixed `VIBARR_` (`VIBARR_LIDARR_URL`, `VIBARR_PLEX_TOKEN`, …); `.env.example`
  with placeholders; `docker-compose.yml`; `.gitignore` must exclude `.env`, `LOCAL-ENV.md`, `cookies.txt`,
  `data/`, caches.
- Unraid template `unraid/vibarr.xml`: container `vibarr`, `/mnt/user/appdata/vibarr:/config`,
  `/mnt/user/Music:/music`, `/mnt/user/Media/MusicVideos:/musicvideos`, port `8484:8484`, labels
  `net.unraid.docker.managed=dockerman`, `net.unraid.docker.webui=http://[IP]:[PORT:8484]`,
  `net.unraid.docker.icon=…`. Version/autostart must work in the Docker tab.
- README must let a stranger install it: what it does, two install paths (compose, Unraid), config table, Plex
  setup (both modes), first-run walkthrough, troubleshooting. `docs/plex-integration.md`,
  `docs/operations.md` (cookies, bot checks, geo-blocks, disk maths: ~80–120 MB per 1080p 4-min video, warn under
  10% free), `docs/troubleshooting.md`, `CHANGELOG.md`, `docs/DECISIONS.md`.

## Public-repo hygiene (hard gate)

- No secrets anywhere in history — tokens only in `.env`/env vars, never in code, tests, docs, fixtures, CI logs.
- No operator identifiers: hostnames, IPs, share names, Plex section keys, library counts, real library dumps.
  Fixtures are hand-written (`example.test`, `Artist One`, `Album One`) — never exports of a live instance.
- CI runs a hygiene job over tracked files: reject RFC1918 addresses, `/home/<user>` and `/Users/<user>` paths,
  `BEGIN … PRIVATE KEY`, and any `*_TOKEN=`/`*_API_KEY=` with a value. Before every push, the coder also greps
  the tree for the operator token list in `LOCAL-ENV.md` and reports the result.
- MIT `LICENSE` at the root, no CLA, no contributor paperwork. Public issue templates are optional; do not add
  CODEOWNERS pointing at anything private.
- Commit history is the deliverable: one commit per milestone (M0…M4) with a real message; no squashed blob at
  the end.

## Non-goals (say no explicitly)

No web player or transcoding (Plex does that). No YouTube subscriptions/feeds/shorts/livestreams. No audio
downloading (Lidarr owns that). No torrent/usenet. No multi-user or OAuth. No re-download of existing files. No
writes outside `/config`, `/musicvideos`, and the video files it creates inside `/music`. No editing existing
audio/video. No transcoding/QSV pipeline — files are stored as downloaded; point Tdarr at the folder if HEVC is
ever wanted. No analytics/telemetry of any kind.

## Engineering rules

- Python 3.12, type hints, `ruff` + `mypy --strict`, no `Any` in public signatures.
- Every external call (Lidarr, Plex, YouTube, IMVDb, MusicBrainz) behind an adapter with timeout, retry and a
  replayable fixture — tests never touch the network.
- Structured JSON logs with `job_id`; the UI tails them. Secrets never logged.
- Forward-only idempotent migrations; `.part` + atomic rename; partial files cleaned on start.
- Every decision that could misname or delete a file is logged with its inputs.

## Milestones

| # | Deliverable | Acceptance |
|---|---|---|
| M0 | Skeleton, config, DB, migrations, Dockerfile, healthcheck, CI (pytest+ruff+mypy+hygiene), MIT LICENSE, README stub, **public repo created and first push** | `docker run` serves `/api/health`; CI green; `git ls-files` clean of `.env`/`LOCAL-ENV.md`; repo URL public |
| M1 | Lidarr + Plex artist import, artist list UI, channel resolution with overrides | every connected artist visible; ≥ 80% resolve a verified channel; overrides persist |
| M2 | Discovery + scoring + review queue, no downloads | on 20 seeded artists, ≥ 90% of auto-accepted picks are genuinely official (hand-scored fixture set committed) |
| M3 | Download engine, naming, NFO, idempotency, resume | second run downloads nothing; files pass `ffprobe` (h264/aac/mp4/faststart); restart mid-queue resumes |
| M4 | Plex refresh, dry-run, notifications, metrics, Unraid template, docs | three artists end-to-end visible in Plex with correct titles; template installs and shows version/autostart |

Ship M0–M4 as v0.1.0, tags and CHANGELOG updated. Do not start M5.

## Open decisions (defaults chosen — flag, don't stall)

1. **Default placement**: `inline` (attaches to tracks, writes into the music share) with `symlink` documented as
   the compromise and `global` for read-only music shares.
2. **IMVDb**: optional, default off (key required, search API down, v1 retiring) but adapter-ready.
3. **Lidarr write-back**: read-only. Unmatched videos never create Lidarr entries.

## Reporting back

Per milestone: what runs, exact commands, real output, test results, repo URL and CI state, and what remains
unverified. If a Plex behaviour cannot be confirmed without touching the operator environment, say so and give
the one command to check it — do not assume. Never paste secrets or operator identifiers into the report.
