# Operations

Day-to-day running: cookies and bot checks, geo-blocks, disk budgeting, notifications, metrics, backups and the
scheduled jobs.

---

## 1. The jobs

| When | What | Where it comes from |
|---|---|---|
| every 6 h | `sync_artists` — re-import artists and tracks, re-check videos against them when `VIBARR_REQUIRE_TRACK_MATCH` is on, seed channels for anyone unresolved | `ArtistRefreshScheduler` |
| `VIBARR_SWEEP_CRON` (default 03:30) | enqueue one `download` job per approved, unplaced video | `NightlySweepScheduler` |
| continuously | the worker drains the queue; the download pool runs `VIBARR_CONCURRENCY` yt-dlp processes | `Worker`, `DownloadPool` |
| after each batch | Plex partial scan + artist metadata refresh (debounced) | `plex_refresh` |
| after each batch | at most four notifications | `notify` |

The CLI runs the same code by hand: `sync-artists`, `resolve-channels`, `discover`, `sweep`, `resume`, `upgrade-ytdlp`,
`nfo-refresh`, `rename-share`, `upgrade-share`, `migrate`, `version`. Useful for a first run and for debugging,
since each prints one JSON line.
`nfo-refresh` rewrites the NFO + artwork sidecars for obtained videos in the music-videos share with the configured
`VIBARR_NFO_PROFILE` and prints `{"checked", "written", "unchanged", "missing", "skipped_outside"}`; it is
idempotent (a second run reports `written: 0`), never touches media or audio files and ignores `VIBARR_WRITE_NFO`.
On `plex-series` it writes the series sidecar set (`tvshow.nfo`, the episode `<episodedetails>` NFO and art,
show/season art) and refuses a flat share (run `upgrade-share` first); the CLI reports a maintenance failure as
one JSON error line on stderr with exit code 1.
`rename-share` moves existing music-videos-share files off the Plex type token (v0.5.0 wrote
`<Artist> - <Song>-video.mp4`) to the tokenless share name, renames their same-stem sidecars and updates
`video.path`; it prints `{"checked", "renamed", "unchanged", "missing", "outside", "conflicts"}`, is idempotent
(`renamed: 0` on a second run), never overwrites (a collision is counted as `conflicts` and both files and the row
are left untouched), leaves a missing video's sidecars alone, refuses paths outside `VIBARR_MUSICVIDEOS_DIR`
(`outside`), never touches media content, makes no network call, creates no job row and exits 0 after a completed
pass.
`upgrade-share` moves an existing v0.6.x music-videos share into the `plex-series` layout in place (show folder
per artist, `Season 01`, `Artist - S01E<nn> - Song.mp4`, `tvshow.nfo` + episode `<episodedetails>` NFOs +
show/episode art); it prints `{"checked", "moved", "unchanged", "missing", "outside", "conflicts",
"sidecars_removed"}`, updates `video.path` and the persisted episode number (never renumbers), never rewrites media
bytes, never overwrites (a collision is `conflicts` and the row is left untouched), refuses paths outside
`VIBARR_MUSICVIDEOS_DIR` (`outside`), is idempotent (`moved: 0` on a second run), removes the superseded
old-stem sidecars, is one-way (back up first), makes no network call, creates no job row and exits 0 after a
completed pass.

Pause without stopping the container: **/ui/jobs → Pause** (or `POST /api/queue/pause`). In-flight downloads
finish; nothing new is claimed. Resume with **/ui/jobs → Resume**, `POST /api/queue/resume` or
`python -m vibarr.cli resume`. A `SIGTERM` (container stop) drains for `VIBARR_DRAIN_TIMEOUT_S` (default 300 s),
then terminates; the interrupted download's `.part` stays in `<musicvideos>/.staging/<video_id>/` and resumes on
the next start.

---

## 2. PO tokens, cookies and bot checks

YouTube answers automated clients with "confirm you're not a bot" from many networks. Vibarr classifies that as
`bot_check` and handles it in three steps.

**Treat cookies as required.** On a live Unraid install (2026-12-10) YouTube refused every video tested — the
default client, the embedded fallback and five other player clients — with one exception out of six, and the
exception did not repeat on a second run. The fallback below is worth having, but plan on exporting cookies.

**1. PO tokens through an optional external bgutil provider.** Vibarr's image bundles Deno 2.9.8 and the GPL-3.0
yt-dlp plugin `bgutil-ytdlp-pot-provider` 2.0.2 (bbilly1 fork commit `9b8f5e8`, the source that provides the
`disable` flag; see `THIRD_PARTY_NOTICES.md`). Vibarr does not generate PO tokens itself; it talks to an external
bgutil HTTP provider (the same sidecar TubeArchivist uses, default port 4416). Run one on your LAN (keep it on
loopback/LAN — it is unauthenticated), then set `VIBARR_POT_PROVIDER_URL=http://<provider-host>:4416`. When set,
every yt-dlp invocation — the first attempt and the `tv_embedded` bot-check retry — carries
`--extractor-args youtubepot-bgutilhttp:base_url=<url>`; the plugin mints tokens through `GET /ping` and
`POST /get_pot` and logs `Generating a <context> PO Token for <client> client via bgutil HTTP server`. When the
variable is empty, Vibarr passes `--extractor-args youtubepot-bgutilhttp:disable=true`, so the plugin is listed
`bgutil:http-2.0.2 (external, unavailable)` and never probes `127.0.0.1:4416`. No token is ever logged or stored
by Vibarr. The image also bundles yt-dlp's EJS challenge-solver scripts (`yt-dlp-ejs` 0.9.0 — `docs/DECISIONS.md` 49), which yt-dlp needs to solve YouTube's `n` challenge; without them a download fails `no_stream` with `n challenge solving failed`. Health check: `curl -sS http://<provider-host>:4416/ping` → `{"server_uptime":…,"version":"2.0.2"}`.

**2. Player-client fallback (on by default).** With `VIBARR_YTDLP_PLAYER_CLIENT=auto` the first attempt uses
yt-dlp's normal client, exactly as before. If — and only if — the run classifies as `bot_check`, Vibarr retries
that job **once** with `--extractor-args youtube:player_client=tv_embedded`, the embedded player client. On some
egresses it answers with no credentials at all and still offers H.264 (`avc1`) up to 1080p plus AAC (`mp4a`), so
the format ladder does not change. It is one retry per job, not a loop: a second bot check ends the job as
`bot_check`, and the video's failure lands on `/metrics` and in the notification. On `yt-dlp==2026.12.06` the
`tv_embedded` client name was removed upstream, so yt-dlp logs `Skipping unsupported client "tv_embedded"` and
uses its own default clients; the flag is kept so the pinned behaviour remains explicit and a future/re-pinned
yt-dlp can still honour it.

To pin a client instead, set the variable to any yt-dlp `player_client` name (lowercase; a comma-separated list is
accepted, e.g. `default,tv_embedded`):

```bash
VIBARR_YTDLP_PLAYER_CLIENT=tv_embedded     # always use this client; no automatic fallback
```

A pinned client replaces the first attempt and turns the fallback off, so a wrong pin fails visibly with
`bot_check` instead of being papered over.

**3. Cookies, when the fallback is not enough.**

1. Export cookies for `youtube.com` in Netscape format (`cookies.txt`) from a browser you use normally.
2. Mount it read-only: `-v /your/cookies:/cookies:ro` and set `VIBARR_COOKIES_FILE=/cookies/cookies.txt`.
3. Nothing else. At the start of every download job Vibarr copies that file to
   `<config>/cookies/session.txt` (mode `0600`) and passes **the copy** to yt-dlp, because yt-dlp writes the jar
   back to the file it reads — a read-only mount would fail. Neither path is ever logged.

Retry a dead job once the cookies are in place (or after changing the client): **/ui/jobs → Retry**, or
`POST /api/queue/{job_id}/retry` (grants exactly one more attempt).

**A bot check pauses the queue.** The first `bot_check` pauses the queue, so the remaining videos stay `queued`
instead of failing one after another; downloads already running finish (and may hit the same check). The queue
stays paused until you resume it. Fix access, resume (§1), then **Retry** the failed video. `/ui/jobs` shows
`paused (bot_check)`.

Cookies expire. When bot checks come back, re-export. Cookies are personal credentials: keep the file out of the
repository, out of screenshots and out of the notification payloads (Vibarr never puts them there).

---

## 3. Geo-blocks and other failure classes

| Class | Meaning | What to do |
|---|---|---|
| `geo_blocked` | the upload is not available from your network's country | nothing to fix; the video is skipped and retried only if you retry the job. A VPN changes the picture only if the whole container uses it |
| `members_only` | channel members only | cannot be fetched without a membership cookie; leave it failed |
| `removed` | the video is gone or private | permanently unrecoverable; reject the video in the UI |
| `age_gated` | sign-in required to watch | cookies from a signed-in session usually fix it |
| `bot_check` | automated client challenge | see §2: set `VIBARR_POT_PROVIDER_URL` to a PO token provider, cookies, or the embedded client; never retried by the job policy |
| `no_stream` | no H.264/AAC stream the selector accepts | the file is not transcoded by design (a non-goal); the video is reported, not faked |

Each class has its own counter on `/metrics` (`vibarr_download_failures_total{error_class=...}`) so a rising
class is visible without reading logs.

---

## 4. Disk maths

A 1080p music video of about four minutes is **80–120 MB** as H.264/AAC MP4. Budget accordingly:

| Videos | Approximate space |
|---|---|
| 100 | 8–12 GB |
| 1 000 | 80–120 GB |
| 10 000 | 0.8–1.2 TB |

Plus a small per-file overhead for the `.nfo` and `<stem>-thumb.jpg` sidecars (tens of kilobytes), and the
staging copy of anything currently downloading (the file exists twice for a few seconds).

Vibarr warns when free space on the music-video filesystem drops below `VIBARR_DISK_WARN_PCT` (default **10 %**)
— checked on every sweep, notified at most once a day. Below that threshold, place new videos somewhere else or
grow the share; a full share during a download leaves a resumable `.part`, not a truncated file.

Free-space check by hand:

```bash
df -h /mnt/user/Media/MusicVideos       # or whatever your music-video share is
```

Cleanup rules Vibarr applies at every start and sweep:

- only Vibarr's own orphaned `.vibarr-*.part` files older than one hour are removed from the music and music-video trees;
- `.staging/<video_id>/` entries older than 7 days are removed;
- with `VIBARR_REQUIRE_TRACK_MATCH=true` (the default), a complete Lidarr sync deletes downloaded videos in the
  music-videos share that match no track Lidarr lists for their artist, with their own sidecars; in `symlink`
  mode also the link Vibarr created for them in the album folder. Audio, shared artwork, videos placed beside a
  track and videos you approved or relinked are never deleted, and nothing is deleted for an artist whose Lidarr
  track list is missing or incomplete;
- a video you delete (`POST /api/videos/{id}/delete` or the MCP tool `delete_video`) is removed from the
  music-videos share with its own sidecars, and in `symlink` mode its album link. It is recorded as a
  `video_deleted` event;
- nothing else is ever deleted. Otherwise a file Vibarr placed is only removed when *you* relink it.

---

## 5. Notifications

Exactly four, all off until `VIBARR_NOTIFY_URL` is set. The body is plain text; the `Title:` and `Tags:` headers
are what ntfy reads (a generic webhook consumer can ignore them).

| Kind | When | Debounce |
|---|---|---|
| `batch_finished` | a sweep finished (counts, failures, pauses) | one per sweep |
| `artist_first_failure` | an artist's download failed | once per 24 h, or immediately if the failure class changes |
| `bot_check_detected` | a bot check was hit, or one paused the queue | once per hour; also once at each pause |
| `disk_below_threshold` | free space under `VIBARR_DISK_WARN_PCT` | once per day |

ntfy example: `VIBARR_NOTIFY_URL=http://ntfy.example.test/vibarr-topic`. The URL carries your topic — it is
never logged and never placed in a payload.

---

## 6. Metrics

`GET /metrics` needs `X-Api-Key`. Everything is computed from the local database; nothing is pushed anywhere
(telemetry is an explicit non-goal). The series:

```
vibarr_up
vibarr_artists_total
vibarr_videos_total{status="discovered|queued|downloading|downloaded|unlinked|failed|skipped|rejected|ignored"}
vibarr_candidates_total{status="pending|auto|approved|rejected"}
vibarr_downloads_total
vibarr_download_failures_total{error_class="bot_check|geo_blocked|members_only|removed|age_gated|no_stream|target_conflict|unknown"}
vibarr_queue_depth
vibarr_plex_refresh_total
vibarr_plex_refresh_failures_total
vibarr_jobs_total{state="queued|running|done|failed|cancelled|dead"}
vibarr_last_successful_sweep_timestamp_seconds
```

Labels are a fixed vocabulary — never an artist name, path or video title, so scraping does not leak your
library anywhere.

```bash
curl -s -H "X-Api-Key: $VIBARR_API_KEY" localhost:8484/metrics | grep vibarr_download
```

---

## 7. Backup and upgrade

Everything that is not a video lives under `/config` (`VIBARR_DB_PATH`'s parent): the database, the yt-dlp
download archive, cookie copies, the yt-dlp upgrade venv and logs. Back that directory up and you have the whole
state; the videos themselves are in the music/video shares.

Upgrading the container: pull the new image and restart. Migrations are forward-only and idempotent, and run at
start-up. There is no down-migration; a rollback to an older image means restoring `/config` from the backup
taken before the upgrade.

**Upgrading to v0.10.0.**

- Variables you already set stay in force and show as read-only on `/ui/settings`. To edit such a setting on
  the page, start v0.10.0 once, then remove the variable or clear the field, and restart.
- `VIBARR_REQUIRE_TRACK_MATCH=false` is remembered: after removing it the rule stays off until you turn it on
  at the page. It is remembered only once v0.10.0 has started with the variable set, so do not clear it
  during the upgrade itself: that leaves the rule on, and it deletes without a confirmation.
- `VIBARR_MAX_HEIGHT` now works; it was ignored before.
- The MCP endpoint at `/mcp` is on as soon as an API key is set; there is no separate switch. If you do not
  want it, block `/mcp` at your reverse proxy. See [`mcp.md`](mcp.md).
- **Rolling back:** older versions ignore saved settings and refuse cleared (empty) number and switch
  variables. Before a rollback set `VIBARR_REQUIRE_TRACK_MATCH` explicitly; without it v0.9.0 has the rule on
  and deletes files.

**Upgrading from v0.8.x to v0.9.0.** **The upgrade deletes files:** downloaded videos in the music-videos share
that match no track Lidarr lists for their artist are removed with their sidecars. The first complete sync runs
up to six hours after the start, or at once with `docker exec vibarr python -m vibarr.cli sync-artists`.

- To keep everything, set `VIBARR_REQUIRE_TRACK_MATCH=false` *before* upgrading.
- Back up `/config` first.
- Approve or relink the videos you want to keep.
- Every deletion is a `track_rule_deleted` event and log line.

**Upgrading from v0.5.0 to v0.6.0.** v0.6.0 names music-videos-share files without the Plex type token
(`Artist - Title.mp4`), so files placed by v0.5.0 need a one-off rename. After pulling and restarting:

```bash
docker exec vibarr python -m vibarr.cli rename-share            # optional: rename existing share files in place
docker exec vibarr python -m vibarr.cli nfo-refresh             # optional: rewrite sidecars at the new stems
```

`rename-share` renames the video, its same-stem sidecars and `video.path`; it never touches media content, leaves a
colliding target untouched (`conflicts`), and is idempotent. Symlink-mode (unsupported) links in
album folders are **not** repointed by the command (paths outside `VIBARR_MUSICVIDEOS_DIR` are never touched),
and Relink does not repoint them either — fix or remove those by hand.
The rename is one-way: there is no reverse command (renaming files back to `<stem>-video.mp4` and resetting
`video.path` by hand, then `nfo-refresh`, is the manual rollback). Then refresh the Plex section.

**Upgrading from v0.6.x to v0.7.0.** Pull and restart the container: migration `0003` adds and backfills the
`video.episode_number` column (existing placed videos are numbered in publish-date order). Set
`VIBARR_NFO_PROFILE=plex-series`, then a one-off upgrade of the existing share:

```bash
docker exec vibarr python -m vibarr.cli upgrade-share      # one-off: move an existing share into the series layout
docker exec vibarr python -m vibarr.cli nfo-refresh        # optional: rewrite the series sidecars (idempotent)
```

Then set up (or replace) the Plex library per `docs/plex-integration.md` §6 and point
`VIBARR_PLEX_VIDEO_SECTION_ID` at the new section id. The default `kodi` profile and inline placements are
unaffected by the upgrade. `upgrade-share` has no reverse command: back up `/config` and the share first
(rollback in `docs/plex-integration.md` §6.8).

Upgrading yt-dlp without rebuilding the image (YouTube changes often):

```bash
docker exec vibarr python -m vibarr.cli upgrade-ytdlp            # latest
docker exec vibarr python -m vibarr.cli upgrade-ytdlp --version 2026.12.06
```

It installs under `<config>/tools` and takes effect on the next download; the version used for each download is
recorded on the video row, so a regression is attributable. `upgrade-ytdlp` installs only `yt-dlp` into `<config>/tools`; the image's `yt-dlp-ejs` solver is not in that venv, so a self-upgraded yt-dlp can fail `no_stream` with `n challenge solving failed` — install a matching solver into the same venv (`docker exec vibarr /config/tools/bin/pip install yt-dlp-ejs==0.9.0`) or go back to the image's bundled yt-dlp.

Restarting mid-queue is safe: jobs are re-queued, staging files resume, and the archive prevents a second
download of a file that already landed.
