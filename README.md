# Vibarr

**Artist-first archiver for official music videos.** Vibarr reads the artists you already follow in Lidarr,
resolves each artist's official YouTube channel, discovers and scores candidate music videos, downloads the
official ones with yt-dlp, names and places them the way Plex expects, and then refreshes your Plex music
library so the videos appear on the right artist with the right title.

One container. SQLite only — no database server, no external account, no telemetry. Lidarr is used read-only
and Plex is touched with exactly two documented calls (a partial scan and an item metadata refresh).

- **Subscribe, don't curate.** Artists come from Lidarr; channels are resolved automatically (`Lidarr` links →
  MusicBrainz URL relationships → an identity-checked search), and any artist can be overridden by hand.
- **Official only.** YouTube Music `OMV` source, optional IMVDb, channel playlists, then a scored review queue
  for anything uncertain. `UGC`, `ATV` (audio-only) and topic channels are rejected by construction.
- **Plex-legal files.** `Artist - Album - 01 - Title - Title-video.mp4` beside the track (inline, default) or a
  global music-video folder (`Artist - Title.mp4` — files in the music-videos share carry **no** Plex type token,
  because a Movies-type Plex library treats a trailing type token as a local-extra suffix) — or, with
  `VIBARR_NFO_PROFILE=plex-series`, the Plex TV layout `Artist/Season 01/Artist - S01E01 - Song.mp4` — H.264/AAC
  MP4 with `moov` before `mdat`, so clients direct-play.
- **Safe by design.** `.part` + atomic rename for every file, per-decision audit rows, a dry-run page that
  prints the exact target path before anything is written, and no deletion outside directories Vibarr created.
  Files in the music-videos share that match no Lidarr track are deleted by default
  (`VIBARR_REQUIRE_TRACK_MATCH`).
- **Observable.** JSON logs with a `job_id` on every line, a `/metrics` endpoint with real counters, four
  optional notifications (batch finished, first failure per artist, bot check, disk low).

Status: **v0.13.0**. What "done" means for this version is in [`BRIEF.md`](BRIEF.md); the decisions behind it are
in [`docs/DECISIONS.md`](docs/DECISIONS.md). v0.1.1 adds the bot-check player-client fallback described in
[`docs/operations.md`](docs/operations.md) §2. v0.2.0 adds optional PO-token support through an external bgutil
HTTP provider (bundled `bgutil-ytdlp-pot-provider` 2.0.2 plugin + Deno 2.9.8 in the image), also described in
[`docs/operations.md`](docs/operations.md) §2. v0.3.0 adds the read-only Library browse page (`/ui/library`),
which lists every artist with its known music videos marked obtained or not. v0.4.0 adds the Problems page (`/ui/problems`) for failed and ignored downloads with Retry/Ignore/Unignore, and failed downloads are no longer retried automatically. v0.5.0 adds Plex metadata for the Music Videos library: `VIBARR_NFO_PROFILE=plex` writes a Kodi `<movie>` NFO plus Plex local-artwork names for files under `VIBARR_MUSICVIDEOS_DIR`, `nfo-refresh` backfills existing files and `VIBARR_PLEX_VIDEO_SECTION_ID` optionally refreshes that section. v0.6.0 writes music-videos-share filenames without the Plex type token (`Artist - Title.mp4`) so a Movies-type Music Videos library indexes them as items, and adds `rename-share` to rename existing share files, their sidecars and `video.path`; inline names are unchanged. v0.6.1 bundles yt-dlp's EJS challenge-solver scripts (`yt-dlp-ejs` 0.9.0) in the image so YouTube's `n` challenge is solved without a manual `pip install`. v0.7.0 adds the Plex series layout: `VIBARR_NFO_PROFILE=plex-series` writes the music-videos share as a Plex TV library (one show folder per artist, `Season 01`, `Artist - S01E01 - Song.mp4` episodes with `tvshow.nfo`, `<episodedetails>` NFOs and show/episode artwork) for a TV Shows-type library with Plex's first-party **Plex NFO Series** agent, persists Season 01 episode numbers (migration 0003, never renumbered), and adds `upgrade-share` to migrate an existing share tree in place; `kodi`, `plex` and inline names are unchanged. v0.7.1 makes the hourly download budget a hard cap (completed downloads in the rolling hour plus jobs in flight, with an exact CLI sweep claim), writes sidecars through unique .part temp names so concurrent downloads of one artist cannot collide (show-level sidecar failures no longer fail a downloaded video), and redirects / and /ui to /ui/library. v0.8.0 adds content-type screening: a pure classifier tags every candidate with one of thirteen content classes from the upload title (and, after download, from the .info.json description, tags and live status), a cached YouTube oEmbed title probe runs before a would-be auto-accept, only official_music_video auto-accepts (every other class and unmarked is held in review with its tag), official-video download jobs queue at priority 10, placed videos are reclassified from their .info.json, classify-content backfills existing rows, and the library/review/videos pages show class chips with a /ui/review?class=<name> filter (official videos first). v0.9.0 keeps only videos that match a track Lidarr lists (`VIBARR_REQUIRE_TRACK_MATCH`, on by default); upgrading deletes downloaded videos that match none. v0.10.0 adds review by artist with approve all, linked pages, a settings page and an MCP endpoint for agents (`/mcp`). v0.11.0 adds approving a selection of review videos, filters that apply at once, and a layout for phones. v0.11.1 makes the approve buttons readable and stacks table rows on phones. v0.12.0 adds rejecting a selection or a whole filter on the review page. v0.13.0 adds deleting one downloaded video for good, through the API or an agent.

---

## What you need

| Thing | Why |
|---|---|
| Docker (or Unraid 6.10+) | ships as one image: `ghcr.io/passivedesign/vibarr:latest` |
| Lidarr with artists that have track files | the artist and track list, plus the exact filenames inline naming reuses |
| A Plex **music** library | where the videos should show up |
| Free port `8484` | web UI + API |
| A YouTube `cookies.txt` | **required in practice.** YouTube answers automated clients with a bot check from most consumer networks; exporting cookies from a signed-in browser is the only reliable way through. See [docs/operations.md §2](docs/operations.md) |
| A bgutil PO-token HTTP provider (optional) | if you run one (e.g. a TubeArchivist-style sidecar on port 4416), point `VIBARR_POT_PROVIDER_URL` at it; without one Vibarr behaves as before and the bundled plugin is disabled |

ffmpeg and ffprobe are inside the image. You do not need Python, yt-dlp or a scheduled job — the worker and the
schedulers run in the container. The image also bundles Deno 2.9.8 and yt-dlp's EJS challenge-solver scripts (`yt-dlp-ejs` 0.9.0): nothing — not Python, not yt-dlp, not the solver — is installed at runtime.

The `VIBARR_YTDLP_PLAYER_CLIENT=auto` fallback retries a bot-checked download once with YouTube's embedded player
client, which occasionally works without credentials. Expect it to be the exception: on a live Unraid install it
was refused for every video tested but one.

Vibarr's image now bundles Deno 2.9.8 and the `bgutil-ytdlp-pot-provider` 2.0.2 plugin (GPL-3.0, an external
dependency — see [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)). It also bundles yt-dlp's EJS challenge-solver scripts (`yt-dlp-ejs` 0.9.0), which yt-dlp 2026.12.06 needs to solve YouTube's `n` challenge — without them a download fails `no_stream` with `n challenge solving failed` (`docs/DECISIONS.md` 49). Set `VIBARR_POT_PROVIDER_URL` to an external
bgutil HTTP provider and every download attempt (including the `tv_embedded` bot-check retry) asks that provider
for PO tokens. Left empty, Vibarr passes `youtubepot-bgutilhttp:disable=true`, so the plugin never probes
`127.0.0.1:4416`. Cookies remain the documented fallback; see [`docs/operations.md` §2](docs/operations.md).

---

## Install

### Docker Compose

```bash
git clone https://github.com/passivedesign/vibarr.git
cd vibarr
cp .env.example .env          # then edit: API key, Lidarr, Plex, paths
docker compose up -d
curl -fsS localhost:8484/api/health
```

`docker-compose.yml` uses the published image, `read_only: true` with a `/tmp` tmpfs, and three volumes:

```yaml
- /your/config:/config                 # database, archive, cookie copies, yt-dlp upgrades, logs
- /your/music:/music                   # your music library
- /your/musicvideos:/musicvideos       # music videos, staging, artwork
- /your/cookies:/cookies:ro            # usually required: cookies.txt for YouTube bot checks
```

Two rules about those paths:

1. **`/music` must be the same path Lidarr reports.** Inline naming reuses the exact filename and directory of
   the matching track, so if Lidarr sees `/music/Artist/Album (Year)/track.flac`, Vibarr must see the same path
   inside the container. A mismatch is detected and reported (`path_parity`) instead of producing wrong names.
2. **The account running the files must be able to write both shares.** The container starts as root, takes
   ownership of `/config` only, then drops to `VIBARR_PUID:VIBARR_PGID` (default `1000:1000`). On Unraid set
   `99:100` (`nobody:users`).

### Unraid

1. Copy [`unraid/vibarr.xml`](unraid/vibarr.xml) to `/boot/config/plugins/dockerMan/templates-user/` — or paste
   its raw GitHub URL into **Docker → Add Container → Template**.
2. Set `VIBARR_API_KEY` (required), the Lidarr URL/key and the Plex URL/token, and check the three paths:
   `/config` → `/mnt/user/appdata/vibarr`, `/music` → your music share (`/mnt/user/Music` by default),
   `/musicvideos` → `/mnt/user/Media/MusicVideos`.
3. Apply. The Docker tab shows the container as a managed template with the Vibarr icon; toggle **Auto-start**
   there to have it come up with the array.

The template pins `VIBARR_PUID=99` / `VIBARR_PGID=100`, which is what lets the dropped process write both shares.

### Build it yourself

```bash
docker build -t vibarr:local .
docker run --rm -d --name vibarr -p 8484:8484 \
  -v /your/config:/config -v /your/music:/music -v /your/musicvideos:/musicvideos \
  -e VIBARR_API_KEY=dev vibarr:local
```

---

## Configure

Deployment settings (paths, ports, URLs, keys) are environment-only. The behaviour settings, marked ✎ below, can
also be edited on `/ui/settings` or through `PATCH /api/settings`, and apply without a restart. The order of
precedence is:

1. a variable that is set: it wins, and the page shows the setting read-only (changing it needs a restart);
2. a value saved on the page or through the API (kept in the database);
3. the default.

An empty number, switch or schedule variable counts as not set; an empty `VIBARR_SCORE_KEYWORDS` means "no
keywords". A change that could delete files (turning the track-match rule on, or lowering the duration tolerance
while it is on) first shows the list and needs a confirmation.

Missing integration settings do not stop the service (`/api/health` must work for the container healthcheck); the
dependent feature reports the problem when used. Invalid values fail fast with a message naming every offending
variable.

### Essentials

| Variable | Default | Notes |
|---|---|---|
| `VIBARR_API_KEY` | — | **required**; `X-Api-Key` for `/api/*`, `/metrics` and `/mcp`. Empty ⇒ those routes answer 503 |
| `VIBARR_UI_PASSWORD` | `""` | HTTP Basic user `vibarr` on `/ui/*`; empty = open to your LAN (logs a startup warning) |
| `VIBARR_LIDARR_URL` | `""` | e.g. `http://lidarr.example.test:8686/api/v1` |
| `VIBARR_LIDARR_API_KEY` | `""` | Lidarr → Settings → General |
| `VIBARR_PLEX_URL` | `""` | e.g. `http://plex.example.test:32400` |
| `VIBARR_PLEX_TOKEN` | `""` | Plex → Settings → Troubleshooting → Get token |
| `VIBARR_PLEX_SECTION_ID` | `0` | `0` discovers your artist-type (music) section automatically |
| `VIBARR_PLEX_VIDEO_SECTION_ID` | `0` | optional movie-type Music Videos section to refresh after a batch that placed videos; `0` = off |
| `VIBARR_PLEX_REFRESH` | `auto` | `auto` scans + refreshes after every batch; `never` = files only |
| `VIBARR_MUSIC_DIR` | `/music` | container path of the music share (path parity with Lidarr) |
| `VIBARR_MUSICVIDEOS_DIR` | `/musicvideos` | container path of the music-video share |
| `VIBARR_OUTPUT_MODE` | `inline` | `inline` or `global` (`symlink` is accepted but **unsupported**) |
| `VIBARR_PUID` / `VIBARR_PGID` | `1000:1000` | uid/gid the service drops to (Unraid: `99:100`) |
| `VIBARR_DB_PATH` | `/config/vibarr.db` | every other piece of state lives beside it |
| `VIBARR_TIMEZONE` | `Etc/UTC` | scheduler timezone (IANA name) |
| `VIBARR_PORT` | `8484` | listen port |

### Downloads and pacing

| Variable | Default | Notes |
|---|---|---|
| `VIBARR_CONCURRENCY` ✎ | `2` | concurrent yt-dlp processes (1–4) |
| `VIBARR_MAX_DOWNLOADS_PER_HOUR` ✎ | `20` | rolling hourly cap |
| `VIBARR_MAX_HEIGHT` ✎ | `1080` | quality cap in the format selector |
| `VIBARR_SWEEP_CRON` ✎ | `30 3 * * *` | nightly sweep (crontab, five fields) |
| `VIBARR_QUIET_HOURS` ✎ | `""` | `HH:MM-HH:MM` pauses downloads inside the window |
| `VIBARR_BACKFILL_DEPTH` ✎ | `30` | newest N channel uploads considered per artist |
| `VIBARR_COOKIES_FILE` | `""` | read-only cookie jar; copied writable per job, never logged |
| `VIBARR_YTDLP_BIN` | `yt-dlp` | `<config>/tools/bin/yt-dlp` wins when present |
| `VIBARR_YTDLP_PLAYER_CLIENT` | `auto` | `auto` = normal client, then one retry with `tv_embedded` on a bot check; an explicit player_client name pins it |
| `VIBARR_POT_PROVIDER_URL` | `""` | optional external bgutil HTTP PO-token provider base URL (`http`/`https`); empty = bundled plugin disabled; when set every attempt carries `youtubepot-bgutilhttp:base_url=<url>` |
| `VIBARR_DRAIN_TIMEOUT_S` | `300` | SIGTERM grace period for in-flight downloads |

### Discovery and scoring

| Variable | Default | Notes |
|---|---|---|
| `VIBARR_ARTIST_SOURCE` | `lidarr` | `lidarr`, `plex`, or `both` |
| `VIBARR_CHANNEL_SEARCH` ✎ | `true` | search fallback; results need approval before they can auto-accept |
| `VIBARR_SKIP_ARTISTS_WITHOUT_TRACKS` ✎ | `true` | inline mode has nothing to attach to otherwise |
| `VIBARR_SCORE_AUTO_ACCEPT` ✎ | `80` | score at or above ⇒ auto-accepted |
| `VIBARR_SCORE_REVIEW_MIN` ✎ | `50` | at or above ⇒ review queue; below ⇒ rejected |
| `VIBARR_SCORE_W_*` ✎ | see `.env.example` | individual signal weights |
| `VIBARR_SCORE_KEYWORDS` / `VIBARR_SCORE_KEYWORD_PENALTY` ✎ | see `.env.example` | title penalties (`live`, `lyric`, `karaoke`, …) |
| `VIBARR_DURATION_TOLERANCE_S` ✎ | `25` | hard duration ceiling for a match |
| `VIBARR_REQUIRE_TRACK_MATCH` ✎ | `true` | only keep videos that match a track Lidarr lists (title and duration, with or without a file). Others are rejected as `no_track_match`, and **already downloaded ones are deleted** from `VIBARR_MUSICVIDEOS_DIR` after a complete Lidarr sync. Approve or relink a video to keep it. `false` = v0.8.1 behaviour |
| `VIBARR_PROBE_TITLES` ✎ | `true` | probe a would-be auto-accepted candidate's real YouTube title through oEmbed before deciding; `false` classifies the stored title only (the review band is never probed in discovery) |
| `VIBARR_PROBE_TIMEOUT_S` | `5` | per-request oEmbed timeout in seconds (1–60; at most one retry) |
| `VIBARR_PROBE_LIMIT` | `500` | default `N` for `classify-content --probe`: the most oEmbed titles one run fetches |
| `VIBARR_WRITE_NFO` | `true` | Kodi-style musicvideo NFO + artwork beside each file |
| `VIBARR_NFO_PROFILE` | `kodi` | `kodi` = Kodi musicvideo NFO beside every file (default); `plex` = Kodi movie NFO + Plex local-artwork names for files under `VIBARR_MUSICVIDEOS_DIR` (Plex NFO Movie agent); `plex-series` = Plex NFO Series TV layout for that share (artist = show, `Season 01`, `S01E01` episodes, `tvshow.nfo` + `episodedetails` NFOs + show/episode art — a TV Shows-type Plex library); inline files keep `kodi` |
| `VIBARR_IMVDB_ENABLED` / `VIBARR_IMVDB_KEY` / `VIBARR_IMVDB_ENTITY_CSV` | off | optional secondary source; search API is retired |

### Ops

| Variable | Default | Notes |
|---|---|---|
| `VIBARR_NOTIFY_URL` | `""` | ntfy topic or webhook URL; empty = notifications off |
| `VIBARR_DISK_WARN_PCT` ✎ | `10` | free-space warning threshold |
| `VIBARR_PLEX_REFRESH_ARTIST_DEBOUNCE_S` | `600` | at most one scan+refresh per artist |
| `VIBARR_PLEX_REFRESH_LIBRARY_DEBOUNCE_S` | `3600` | at most one library-wide listing/scan |
| `VIBARR_LOG_LEVEL` | `INFO` | JSON logs on stderr |

[`.env.example`](.env.example) is the complete, commented list.

---

## Content-type screening (v0.8.0)

Vibarr classifies every candidate's upload title (and, after download, the `.info.json` / `.description` sidecars) into one of thirteen content classes: `official_music_video`, `official_visualizer`, `official_lyric`, `official_audio`, `live`, `concert`, `interview`, `behind_the_scenes`, `cover`, `remix`, `instrumental`, `karaoke`, `unmarked`. Precedence is deterministic: lyric, visualizer, audio and live markers beat a bare `official` word; `acoustic` is `live`; `Live at/from/in/on …` is `concert`; a bare `official` never qualifies.

**Only `official_music_video` auto-accepts.** A would-be auto-accepted candidate is probed once through YouTube oEmbed (`VIBARR_PROBE_TITLES`, `true`) to read the real upload `title` (YT Music titles strip the "(Official Audio / Lyric Video / Visualizer)" suffix); the title is cached on the row (`probed_title`, `probed_at`). Every other class — and `unmarked` — that would have auto-accepted is held in the review band (`decision=pending`) with its class stored, never auto-accepted; candidates that were already pending stay pending (tagged), below `review_min` stay rejected, thresholds are unchanged (auto 80, review 50), and human `approved`/`rejected` decisions are never overridden. A probe failure never fails discovery: the stored title decides under the same rule, and a failed probe is cached (`probed_at` set) so it is not retried.

The per-artist settings `content_types`, `max_videos`, `only_matched_track` and `enabled` are not configurable yet: no UI control or API route sets them, and Lidarr sync overwrites `enabled`. By default only `music_video` is on in `content_types`, so the other classes are held in review as above.

Download jobs for `official_music_video` rows are enqueued at `job.priority` 10 and every other download job at 0 (sweep API, nightly sweep, check-now and retry); the existing claim order `priority DESC, id ASC` spends the hourly budget on official videos first.

After placement the `.info.json` / `.description` sidecars already written beside every video are read and the class is persisted with its source (`info_json`/`description`) and evidence; a placement whose sidecar class differs from the pre-download class records a `content_mismatch` event, otherwise `content_classified`. Nothing is deleted or moved. There is no OCR, scene or frame analysis in this release (ffmpeg scene-cut and frame-hash probes did not separate the classes; OCR of video frames is a future option), and IMVDb stays off.

The maintenance command classifies existing rows from their stored titles with no network; `--probe --limit N` fetches oEmbed titles for unprobed auto/review rows (cached, at most `N` per run), holds auto or queued-not-started rows whose class is not `official_music_video` and cancels their `queued` download jobs, and walks placed videos reading their `.info.json` when present; it is idempotent and prints one JSON summary line:

```bash
docker exec vibarr python -m vibarr.cli classify-content
# {"scanned": 18721, "updated": 0, "unchanged": 18721, "probed": 0, "probe_failed": 0,
#  "held": 0, "jobs_cancelled": 0, "placed_checked": 0, "placed_updated": 0, "placed_missing": 0}
docker exec vibarr python -m vibarr.cli classify-content --probe --limit 500
```

Run `classify-content --probe` before the next `discover` (the probe is sequential and cached; the review band is only probed by this command); a second run reports no changes. It creates no job row, and `--probe` is an explicit operator request that ignores `VIBARR_PROBE_TITLES`.

---

## Plex setup

Plex finds music videos in exactly two places, and Vibarr supports both. Full detail — including the six
filename tokens and the refresh requirement — is in [`docs/plex-integration.md`](docs/plex-integration.md).

### Inline (default)

Videos land **beside the matching track**, named after it:

```
Music/Artist/Album (2010)/Artist - Album - 01 - Title.mp4        ← your audio
Music/Artist/Album (2010)/Artist - Album - 01 - Title - Title-video.mp4
```

No Plex setting is needed: the artist's album already exists, and Plex picks the video up on a refresh.
`Artist videos must be in a directory that contains at least one music track for the artist` — which inline
mode guarantees, because the track is what the name is taken from.

### Global (read-only music shares)

Videos go to the music-video share instead:

```
MusicVideos/Artist/Artist - Title.mp4
```

Set **Settings → Server → Extras → Global music video path** to that folder in Plex, and leave `VIBARR_MUSIC_DIR`
alone. Use this when Lidarr's music share is not writable by the Vibarr user.

The share layout is also the stored file in `symlink` mode, which is **unsupported**. Share files omit every Plex
music-video type token (`-video`, `-live`, `-lyrics`, `-concert`, `-interview`, `-behindthescenes`) and never use
a Movies local-extra suffix, because a Movies-type Plex library treats a trailing type token as a local-extra
suffix and attaches the file as an extra (or drops it) instead of indexing it as a library item — the content type
stays in the NFO and tags. Inline files and the symlink names in album folders keep `-video`. Provenance: Plex's
*Adding Local Artist and Music Videos* lists the six tokens, defaults an omitted token to `-video`, and its own
global-folder examples include tokenless names; Plex's *Local Files for Movie Trailers and Extras* lists eight
movie extra suffixes and does **not** name `-video`; the trailing-`-video` drop in a movie library is
forum-reported and was verified live against Plex Media Server 1.43.6 (`findings §V4-1.1–§V4-1.3`).

### After the first run

Both modes need a **refresh**, not just a scan: a scan alone does not attach a new local video to an existing
artist. Vibarr does both, per completed batch:

1. `GET /library/sections/{id}/refresh?path=<artist directory>` — partial scan,
2. `PUT /library/metadata/{ratingKey}/refresh` — the artist item refresh.

Debounced to one per artist per 10 minutes and one library-wide operation per hour, so a large sweep does not
hammer Plex. Failures are shown on **/ui/settings** and recorded as `plex_refresh` audit rows; they never stop a
download batch. You can trigger a pass by hand with **Settings → Refresh Plex now** or
`POST /api/plex/refresh`.

### Plex metadata for music videos (Plex NFO Movie)

For a **Movies-type** "Music Videos" library pointing at the music-videos share, Vibarr can write the metadata
sidecars Plex's first-party **Plex NFO Movie** agent reads:

1. Set `VIBARR_NFO_PROFILE=plex` (default `kodi`). Files stored under `VIBARR_MUSICVIDEOS_DIR` (global and
   symlink placements) then get a Kodi-valid `<movie>` NFO at `<video stem>.nfo` beside the file plus Plex's
   documented per-file local artwork: `<video stem>.jpg` (poster) and `<video stem>-fanart.jpg` (background).
   `<video stem>` is the tokenless share name (`Artist - Title.mp4`), so the sidecars follow `Artist - Title.*`.
   Inline-placed files keep the Kodi `<musicvideo>` NFO unchanged.
2. In Plex, edit the Music Videos library → **Advanced → Agent → Plex NFO Movie** (requires Plex Media Server
   1.43.1 or newer), then refresh the section once.
3. Rewrite the existing library once with the backfill command — it is idempotent and needs no re-download:

   ```bash
   docker exec vibarr python -m vibarr.cli nfo-refresh
   ```

   It prints one JSON summary line:
   `{"checked": 42, "written": 42, "unchanged": 0, "missing": 0, "skipped_outside": 0}`. A second run reports
   `written: 0`. It never re-downloads, never touches the media (or audio) files, refuses any path outside
   `VIBARR_MUSICVIDEOS_DIR` (counted as `skipped_outside`) and runs without a job row.
4. Optionally set `VIBARR_PLEX_VIDEO_SECTION_ID` to the Music Videos section's id and the existing refresh flow
   also scans that section after a batch that placed videos (same hourly debounce; failures land in the existing
   Plex banner and events).

#### Existing files from v0.5.0 or earlier

v0.5.0 wrote share files with a trailing `-video` token (`Artist - Title-video.mp4`), which the Plex movie
scanner treats as a local-extra suffix. Rename them, their same-stem sidecars and the recorded `video.path` in
place with:

```bash
docker exec vibarr python -m vibarr.cli rename-share
```

It prints one JSON line, e.g.
`{"checked": 2, "renamed": 2, "unchanged": 0, "missing": 0, "outside": 0, "conflicts": 0}`. It renames the video
and every same-stem sidecar (`.nfo`, `.jpg`, `-fanart.jpg`, `-thumb.jpg`, `.description`, `.info.json`), updates
`video.path`, never touches media content, refuses paths outside `VIBARR_MUSICVIDEOS_DIR` (`outside`), leaves a
colliding target untouched (`conflicts`, never overwrites), counts already-plain names `unchanged`, leaves the
sidecars of a missing video alone (`missing`), runs without a job row and is idempotent (`renamed: 0` on a second
run). Then run `nfo-refresh` if you want the sidecars re-emitted at the new stems (it is a no-op when they already
match), and refresh the Plex section.

`VIBARR_WRITE_NFO=false` skips the sidecars **at download time** (unchanged behaviour); `nfo-refresh` still writes
them, because it is an explicit request from you. Full detail, mapping table and limitations:
[`docs/plex-integration.md`](docs/plex-integration.md) §5.

### Plex series layout — artist = show, video = episode (`VIBARR_NFO_PROFILE=plex-series`)

`VIBARR_NFO_PROFILE=plex-series` writes the music-videos share as a Plex **TV Shows** library with Plex's
first-party **Plex NFO Series** agent: each artist is a show and each music video is an episode of `Season 01`.

```
MusicVideos/Adele/tvshow.nfo                                    ← <tvshow> (title = artist, plot, premiered, genre, uniqueid)
MusicVideos/Adele/poster.jpg · fanart.jpg                       ← show artwork
MusicVideos/Adele/Season 01/Season01.jpg                        ← season poster
MusicVideos/Adele/Season 01/Adele - S01E01 - Chasing Pavements.mp4
MusicVideos/Adele/Season 01/Adele - S01E01 - Chasing Pavements.nfo  ← <episodedetails>
MusicVideos/Adele/Season 01/Adele - S01E01 - Chasing Pavements.jpg  ← episode thumb
```

1. Set `VIBARR_NFO_PROFILE=plex-series`. `kodi` stays the default; `plex` (the movie layout above) stays for
   rollback; inline files keep the `kodi` profile.
2. For an existing share, run the one-way upgrade — it moves files into `Season 01`, writes the series sidecars
   and persists the episode numbers (back up `/config` and the share first; see the doc for rollback):

   ```bash
   docker exec vibarr python -m vibarr.cli upgrade-share
   # {"checked": 2, "moved": 2, "unchanged": 0, "missing": 0, "outside": 0, "conflicts": 0, "sidecars_removed": 8}
   ```

3. In Plex create a **TV Shows** library pointed at `/media/MusicVideos` with **Advanced → Agent → Plex NFO
   Series**, delete the old Movies-type Music Videos library (a library's type cannot be changed), and set
   `VIBARR_PLEX_VIDEO_SECTION_ID` to the new section id.

Full runbook, mapping tables, limitations and rollback: [`docs/plex-integration.md`](docs/plex-integration.md) §6.

---

## First run

1. **Start the container** and open `http://your-host:8484/` — it redirects to **/ui/library**, the start page (when `VIBARR_UI_PASSWORD` is set the browser asks for HTTP Basic: user `vibarr`, that password).
2. **Import artists.** On first boot, or any time later: `docker exec vibarr python -m vibarr.cli sync-artists`
   (or wait for the six-hourly refresh). The artist grid shows every connected artist and its counts:
   `found / downloaded / unlinked / failed`.
3. **Resolve channels.** `docker exec vibarr python -m vibarr.cli resolve-channels`. Verified official channels
   are seeded from Lidarr links and MusicBrainz; anything found by search stays `inferred` and needs your
   approval in the grid (its candidates can never auto-accept before you approve it).
4. **Discover.** `docker exec vibarr python -m vibarr.cli discover` (optionally `--artist-id N`). Candidates are
   scored; auto-accepted ones go straight to the download queue, the middle band waits in
   **/ui/review**, and rejects are logged with their signals.
5. **Review.** Approve or reject in `/ui/review`; high-scoring picks show the whole score breakdown so a wrong
   call is visible before anything is downloaded. Filter by artist or content class; **Approve all** approves
   everything in the current filter after a confirmation. Tick several cards and use **Approve selected** to
   approve just those on the page. **Reject all** and **Reject selected** work the same way and take every
   video in the set, matched to a track or not; approve one again from **/ui/videos**.
6. **Fix problems.** Open **/ui/problems**: failed downloads are listed with their error class, message, failed-at
   and failure count, and can be **Retried** or **Ignored**. Ignored videos are listed under
   `/ui/problems?view=ignored` and returned with **Unignore**. A failed download is no longer retried by any
   sweep — it waits for you on the Problems page.
7. **Preview.** Open **/ui/dryrun**: every pending video with the exact filename and absolute path for
   `inline`, `global` and `symlink`. Nothing is written by this page — it is the safety check before a sweep.
8. **Download.** `docker exec vibarr python -m vibarr.cli sweep` (or wait for `VIBARR_SWEEP_CRON`). The run
   prints `N new, M changed`; running it again with nothing to do prints `0 new, 0 changed`.
9. **Refresh Plex** — automatic after each batch when `VIBARR_PLEX_REFRESH=auto`.

**Browse the library.** Open **/ui/library** for a read-only view: every artist with its "N of M obtained"
counts, a progress bar and a failed badge, searchable by name. The artist page (`/ui/library/{id}`) lists that
artist's known music videos marked **Obtained** (with quality/size/path) or **Not obtained** with its library
state. Nothing on these pages writes anything.

Every file Vibarr writes is recorded as a `file_placed` audit row carrying the naming inputs (mode, track
prefix, song title, token, final path). Nothing outside the music-video tree is ever deleted; the only file
removed from a library directory is the `.part` of a Vibarr placement and a video Vibarr itself placed (on a
relink you asked for).

**Delete one video.** `POST /api/videos/{id}/delete`, or `delete_video` for an agent, removes a downloaded video
and its sidecar files from `VIBARR_MUSICVIDEOS_DIR`. It is then rejected with the reason `owner_deleted` and never
fetched again; approve it to download it again. Videos placed beside a track are refused.

---

## API

All routes need `X-Api-Key: $VIBARR_API_KEY`. `/api/health` is exempt.

| Route | What it does |
|---|---|
| `GET /api/health` | liveness + version + db + yt-dlp version |
| `GET /api/artists` | artists with counts, channels and `enabled` state; `q`, `enabled`, `limit`, `offset` filter and page |
| `GET /api/artists/{id}/tracks` | one artist's tracks with the `track_ref_id` that relink needs; `q`, `limit`, `offset` |
| `GET /api/library/artists?q=` | read-only: every artist with known/obtained/not_obtained/failed counts |
| `GET /api/library/artists/{id}` | one artist's counts and its known music videos (obtained, library_state) |
| `GET/POST /api/artists/{id}/channels` | list, add, override or approve channels |
| `POST /api/artists/{id}/sync` | queue a track refresh for one artist |
| `POST /api/sync` | queue a full sync of artists and tracks |
| `POST /api/artists/{id}/dry-run` | exact target path + filename for every pending video, every mode |
| `GET /api/videos` | videos with `video_id`, `track_match`, `match_confidence`, status, score signals (`status=ignored` accepted); filters `status`, `artist_id`, `decision`, `pending`, `content_class`, `error_class`, `album`, `track_ref_id` |
| `POST /api/videos/approve-all` | approve the review queue (`content_class`, `artist_id`); without `confirm` a dry run with the counts |
| `POST /api/videos/{id}/approve` · `/reject` · `/relink` | review decisions and track linking |
| `POST /api/videos/{id}/retry` | retry a failed/ignored video as a fresh download job |
| `POST /api/videos/{id}/ignore` | ignore a video; stops future sweeps until unignored |
| `POST /api/videos/{id}/unignore` | return an ignored video to `discovered` |
| `POST /api/videos/{id}/delete` | delete a downloaded video and its sidecar files from the music-videos share; returns `artist`, `title`, `deleted_files`, `bytes_freed`. 422 = refused, with the reason; 500 = a file could not be removed, repeat to finish |
| `GET /api/queue` · `POST …/pause` `…/resume` `…/{id}/retry` `…/{id}/cancel` | the download queue; `type=<job type>` or `all`; also `pause_reason`, `counts`, `downloads_last_hour`, `max_downloads_per_hour` |
| `POST /api/plex/refresh` | queue one Plex scan + refresh pass |
| `GET /api/plex/status` | refresh configuration, debounce windows, recent failures |
| `GET /api/stats` | flat counts: artists, videos, candidates, jobs |
| `GET /api/settings` | every behaviour setting with its value, source, default and when it takes effect; ignored saved values |
| `PATCH /api/settings` | `{"values": {...}}`, all or none; `null` returns a setting to its default. 422 = invalid, 409 = confirm first |
| `GET /metrics` | Prometheus exposition (also key-protected) |
| `POST /mcp` | the MCP endpoint for agents (streamable HTTP) |

A change that can delete files answers 409 with the list and a token, and saves nothing:

```bash
curl -s -X PATCH -H "X-Api-Key: $VIBARR_API_KEY" -H "Content-Type: application/json" \
  -d '{"values": {"require_track_match": true}}' localhost:8484/api/settings
# 409 {"detail": {"message": "...", "changed": {...},
#      "removal": {"deletes": [...], "rejects": [...], "files_kept": 0, "size_bytes": 0},
#      "confirm": "<token>"}}
curl -s -X PATCH -H "X-Api-Key: $VIBARR_API_KEY" -H "Content-Type: application/json" \
  -d '{"values": {"require_track_match": true}, "confirm": "<token>"}' localhost:8484/api/settings
```

`/ui/*` serves the same data: `artists`, `library`, `problems`, `review`, `videos`, `jobs`, `dryrun`, `settings`. Start here: **/ui/library** (also what `/` and `/ui` redirect to); when `VIBARR_UI_PASSWORD` is set every `/ui/*` page asks for HTTP Basic (user `vibarr`, that password). `/ui/review?class=<name>` filters the review queue by content class (official videos first) and `artist_id=<id>` by artist. `/ui/videos` shows every status and takes `artist_id`, `video_id`, `album` and `track_id`. The pages also work on a phone.

---

## Agents (MCP)

An AI agent can manage Vibarr at `http://your-host:8484/mcp`, with the same `X-Api-Key`. Bulk and destructive
actions return a preview first. `delete_video` deletes one video. Setup and the list of tools: [`docs/mcp.md`](docs/mcp.md).

---

## Operations

[`docs/operations.md`](docs/operations.md) covers cookies and bot checks, geo-blocks, disk budgeting
(~80–120 MB per 1080p four-minute video; warn below `VIBARR_DISK_WARN_PCT`, default 10 % free), the notification
set, and what `/metrics` exposes.
[`docs/troubleshooting.md`](docs/troubleshooting.md) goes through every failure class and the Plex/path cases.

## Develop

```bash
pipx install uv==0.14.0        # once; any other uv install method works too
uv sync --locked --extra dev   # creates .venv from uv.lock; without --extra dev the dev tools are removed
. .venv/bin/activate
ruff check . && ruff format --check .
mypy --strict vibarr
pytest -q
VIBARR_API_KEY=dev VIBARR_DB_PATH=/tmp/vibarr.db python -m vibarr.cli serve
```

`uv.lock` pins every Python package, including indirect ones. After changing a dependency **or the version** in
`pyproject.toml`, run `uv lock` and commit both files; CI and the image build fail on a stale lock. To take newer
indirect packages run `uv lock --upgrade`. `pip install -e ".[dev]"` still works but ignores the lock.

Python 3.12+. Tests never touch the network: every adapter has a replayable fixture and an autouse guard fails
the run if a socket opens. Layout: `vibarr/adapters` (one per external service), `vibarr/download.py` (engine),
`vibarr/naming.py` (Plex-legal names), `vibarr/nfo.py` (NFO profiles + series sidecars),
`vibarr/series.py` (persisted episode numbers, show metadata), `vibarr/upgrade.py` (share upgrade),
`vibarr/content.py` (pure content classifier + hold policy), `vibarr/reclassify.py` (content backfill),
`vibarr/adapters/oembed.py` (YouTube oEmbed title probe),
`vibarr/storage.py` (atomic writes), `vibarr/plex_refresh.py`, `vibarr/notify.py`, `vibarr/api` + `vibarr/ui`
(HTTP), `vibarr/cli.py` (subcommands).

## Licence

MIT — see [`LICENSE`](LICENSE).
