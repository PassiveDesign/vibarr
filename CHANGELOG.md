# Changelog

All notable changes to Vibarr. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versioning follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.13.0] — 2026-12-28

### Added

- **Delete one video.** `POST /api/videos/{id}/delete` and the MCP tool `delete_video` remove a downloaded video
  and its sidecar files from the music-videos share and ask Plex to rescan at once. The video is never fetched
  again unless you approve it. The agent tool shows the files first and needs a confirmation. Videos placed
  beside a track, or whose file another video uses, are refused.

## [0.12.0] — 2026-12-27

### Added

- **Review: reject in bulk.** **Reject selected** rejects the ticked videos, and **Reject all** every pending
  video of the current filter, on all pages. Both ask first and show the count and the filter. Videos that
  match no track are rejected too. Each one can be approved again from Videos.

## [0.11.1] — 2026-12-27

### Fixed

- **Approve buttons are readable.** The label was green on blue; it is now dark on green.
- **Tables on a phone.** At 600 px and narrower, each row on the videos, problems, jobs, dry-run and library
  artist pages is stacked, with every value beside its name and all buttons in view. Wider screens keep
  the table.

## [0.11.0] — 2026-12-27

### Added

- **Review: approve a selection.** Tick videos on the review page, or all on the page, and press **Approve
  selected**. A confirmation shows the count and what is skipped, then exactly those videos are approved and
  you return to the same filter and page. Videos the track-match rule would refuse are skipped, as with
  Approve all. No download starts by itself.
- **Phone layout.** Every page fits a narrow screen: the menu wraps, wide tables scroll inside their own
  box, buttons and fields are larger, and the score breakdown on review cards is folded. The layout at
  1200 px and wider is unchanged.

### Changed

- Changing a review filter applies it at once. The Filter button still works without JavaScript.

### Fixed

- **Approve all showed the old count after a filter was picked** until Filter was pressed. The count now
  follows the filter, and the button says when it is filtered.

## [0.10.0] — 2026-12-26

### Added

- **Agent access (MCP).** An MCP server at `/mcp` (streamable HTTP, behind `X-Api-Key`, off without a key)
  with 17 tools to list, review, relink, sync, control the queue and change settings. Bulk approve, sync,
  relink and settings changes that can delete files return a preview first. See `docs/mcp.md`.
- **REST additions:** `POST /api/videos/approve-all` (with a dry run), `POST /api/sync`,
  `GET /api/artists/{id}/tracks`, filters and paging on `GET /api/artists`, more filters on
  `GET /api/videos`.
- **Review: filter by artist**, combined with the content-class filter, and pages of 200. Approve and
  Reject return to the same filter and page.
- **Review: Approve all.** Approves every pending video of the current filter, on all pages, after a
  confirmation with the count. Videos the track-match rule would refuse are skipped and listed with the
  reason; approve one by hand to keep it. No download starts by itself.
- **Linked pages.** Artist names open all their videos in every status. Artists, videos, albums, tracks
  and jobs are linked on the artists, library, review, videos, problems, jobs, dry-run and settings
  pages. `/ui/videos` takes `artist_id`, `video_id`, `album` and `track_id`; `/ui/jobs` takes `job_id`
  and `video_id`.
- **Settings page.** 24 behaviour settings are edited on `/ui/settings` and saved in the database. They
  apply without a restart. A variable that is set wins and shows as read-only.
- **Settings API:** `GET` and `PATCH /api/settings`.
- **Confirmation before deletion.** A change that can make the track-match rule delete files shows the list
  first and needs a confirmation tied to that list.

### Changed

- Titles on these pages open Vibarr's own view; YouTube is a separate link beside them.
- An empty number, switch or schedule variable now counts as not set instead of stopping the start-up.
- The Unraid template leaves **Require track match**, **Sweep cron**, **Downloads per hour** and
  **Concurrency** empty, and `.env.example` comments out the editable variables.
- `/ui/settings` no longer shows directories, the yt-dlp path or Plex failure paths.
- New dependency: `mcp==2.4.1`.
- `GET /api/queue` takes `type` and also reports `pause_reason`, `counts`, `downloads_last_hour` and
  `max_downloads_per_hour`.

### Fixed

- `VIBARR_MAX_HEIGHT` had no effect: the format selector was fixed at 1080.

## [0.9.0] — 2026-12-26

**Upgrading deletes files.** After the first complete Lidarr sync, downloaded videos in the music-videos
share that match no track Lidarr lists for their artist are deleted, with their sidecars. Set
`VIBARR_REQUIRE_TRACK_MATCH=false` before upgrading to keep them, or approve or relink the ones you want.

### Added

- **`VIBARR_REQUIRE_TRACK_MATCH`, on by default.** A video is kept only when its title and duration match a
  track Lidarr lists for the artist, with or without a file. Other videos are rejected with the reason
  `no_track_match`, shown in the API and on `/ui/videos`. `false` restores the previous behaviour.
- **Rejected videos come back.** When a later sync adds a matching track or corrects its duration, the video
  is scored again. Your own Approve, Reject and Relink always win.
- **Migration 0005** adds `track_ref.has_file` and an index. Existing rows, track ids and links are unchanged.

### Changed

- **Every track Lidarr lists is imported**, not only tracks with a file. A video matched to a track without
  a file is placed in the music-videos share as `downloaded`, with its track link.
- `sync-artists` also reports `tracks_fileless`, `videos_rejected`, `videos_restored` and `videos_deleted`.
  `tracks_skipped_fileless` is now always 0.

### Removed files: the limits

- Nothing is deleted for an artist when the Lidarr fetch failed, was incomplete or returned no tracks, or
  when the artist is no longer in Lidarr. Videos of unknown duration are kept when their title matches.
- Only the video and its own sidecars in the music-videos share are removed. In the unsupported `symlink`
  mode, the link Vibarr created for that video in the album folder is removed too, if it still points at
  the deleted file. Audio, shared artwork and videos placed beside a track are never deleted. Each deletion
  is logged and recorded as an event.

## [0.8.1] — 2026-12-25

### Changed

- **`symlink` output mode is now documented as unsupported.** Docs only: the setting is still accepted,
  and Relink creates or repoints no album-folder link.

### Fixed

- **A second video can no longer overwrite the first.** A download whose target name already belongs
  to another video is refused with the new error class `target_conflict`; it is not retried and shows
  on `/ui/problems`. Relink and symlink placement never replace another video's file or a real file.
  Files overwritten before this fix are not restored.
- **Cleanup only removes Vibarr's own temp files** (`.vibarr-*.part`, older than one hour). Other
  programs' `*.part` files are left alone, so orphaned `<name>.part` files left by 0.8.0 or older
  are no longer removed automatically. A CLI `sweep` also leaves the running service's
  `downloading` rows alone.
- **The six-hour refresh no longer re-queues running jobs.**
- **UI actions require a same-origin browser request.** Cross-origin posts, and posts with neither
  `Origin` nor `Referer`, answer 403 (scripts should use `/api/*` with the key). `/ui` pages can no
  longer be embedded in an iframe. An empty UI password now logs a startup warning.
- **Artists are re-enabled** at the next Lidarr sync once they have track files or are monitored again.
- **Reject and Ignore stop queued and retrying downloads.** Retry on a video that is waiting to
  retry makes that job due now.
- **A CLI `sweep` no longer counts its own job as a download in flight**, so it uses every slot and
  the full hourly budget; with a concurrency or hourly cap of 1 it now downloads.
- **A video listed in the download archive but missing no longer stays `downloading`.** It is marked
  failed, and Retry removes the archive entry and downloads it again. Rows already stuck in
  `downloading` are released by one CLI `sweep`; the next nightly sweep or check-now then marks them
  failed so they can be retried.
- **The first bot check pauses the queue** instead of failing the whole backlog. It stays paused until
  resumed on `/ui/jobs`, with `POST /api/queue/resume` or with the new `vibarr resume` command.
- **The notification URL is no longer logged.** `httpx` request lines no longer appear for any
  service.
- **`/docs`, `/redoc` and `/openapi.json` are turned off** and answer 404. They were served without
  authentication, even with a UI password set.
- **Different artists with the same name are no longer merged.** A name match is refused when the
  MBIDs or the Lidarr ids differ, and the second artist gets its own row. For artists merged before
  this fix, the next Lidarr sync separates the tracks; channels, candidates and videos collected
  until then stay on the old row and need a manual check.
- **Approve, Reject and Relink no longer drop a placed video from "obtained".** An `unlinked` video
  whose file is in place keeps its status on Approve and Reject, and becomes `downloaded` on Relink
  even when its file does not move. Videos affected before this fix are not repaired automatically;
  see `docs/troubleshooting.md`.
- **Discovery for a second artist no longer overwrites your Approve or Reject.** When two artists
  share a video, a decision made under one of them now holds for both, and the video stays with
  that artist. Decisions overwritten before this fix are not restored; see
  `docs/troubleshooting.md`.

### Changed

- **Documentation no longer claims per-artist settings are configurable.**
- **All Python packages are locked in `uv.lock`**, including indirect ones, with hashes for those from
  PyPI. CI and the image build install from it with `uv`; `uv` itself is not in the image.

## [0.8.0] — 2026-12-20

### Added

- **Content-type screening.** A new pure classifier (`vibarr/content.py`) reads an upload title —
  and, after download, the `description`, `tags` and `live_status` from yt-dlp's `.info.json` — and
  returns one of thirteen classes: `official_music_video`, `official_visualizer`, `official_lyric`,
  `official_audio`, `live`, `concert`, `interview`, `behind_the_scenes`, `cover`, `remix`,
  `instrumental`, `karaoke`, `unmarked`. Precedence is deterministic: lyric, visualizer, audio and
  live markers beat a bare `official` word; `acoustic` is `live`; `Live at/from/in/on …` is
  `concert`.
- **Pre-download title probe and hold policy (owner decision A).** A would-be auto-accepted
  candidate is probed once through YouTube oEmbed (read `title`); the title is cached on the row
  (`probed_title`, `probed_at`). Only `official_music_video` auto-accepts: every other class and
  `unmarked` is held in the review band (`decision=pending`) with the class stored, never
  auto-accepted. A probe failure never fails discovery — the stored title decides under the same
  rule. New settings `VIBARR_PROBE_TITLES` (true), `VIBARR_PROBE_TIMEOUT_S` (5),
  `VIBARR_PROBE_LIMIT` (500).
- **Per-artist opt-in.** When `artist.content_types` enables a class that has a naming token
  (`lyrics`, `live`, `concert`, `interview`, `behind_the_scenes`), candidates of that class are not
  held and the row's `content_type` is set to the matching naming type; defaults unchanged.
- **Official-video download priority.** Download jobs for `official_music_video` rows are enqueued
  at `job.priority` 10, every other job at 0 (sweep API, nightly sweep, check-now and retry); the
  existing claim order `priority DESC, id ASC` spends the hourly budget on official videos first.
- **Post-download reclassification.** After placement the `.info.json` / `.description` sidecars
  already written beside every video are read and the class is persisted with its source and
  evidence; a placement whose sidecar class differs from the pre-download class records a
  `content_mismatch` event, otherwise `content_classified`. Nothing is deleted or moved.
- **`classify-content` maintenance command.** Classifies stored rows from their titles with no
  network; `--probe --limit N` fetches oEmbed titles for unprobed auto/review rows and holds auto or
  queued-not-started rows whose class is not `official_music_video`, cancelling their queued
  download jobs; walks placed videos reading their `.info.json` when present; idempotent; one JSON
  summary line.
- **UI.** Server-rendered content-class chips on `/ui/library`, `/ui/library/{artist_id}`,
  `/ui/review` and `/ui/videos`; `/ui/review` gains a `?class=<name>` filter and official-first
  ordering; held non-video rows stay approvable/rejectable. `content_class` is exposed by
  `/api/videos` and `/api/library/artists/{id}`.

### Changed

- `signals_json` shape version 2: a `content_class` key (the class, or `null` when scoring ran
  without screening).
- Migration `0004_content_class.sql` adds nullable `content_class`, `content_class_source`,
  `content_class_evidence`, `probed_title` and `probed_at` columns to `video`; existing rows are
  unaffected and stay unclassified until the backfill runs.
- `Vibarr/0.8.0` User-Agent literal (was a stale `0.7.0`).

### Notes

- No OCR, scene or frame analysis, and no new system packages: ffmpeg scene-cut and frame-hash
  probes did not separate official videos from lyric/visualizer/audio uploads. OCR of video frames
  stays a future option (docs/DECISIONS.md 59). IMVDb remains off.

## [0.7.1] — 2026-12-20

### Fixed

- The hourly download budget (`VIBARR_MAX_DOWNLOADS_PER_HOUR`) is now a hard cap on every download path
  (API sweep, nightly scheduler sweep, per-artist check-now, retries): before claiming, the `DownloadPool`
  counts completed downloads in the rolling hour plus download jobs already in flight and claims at most
  `min(concurrency - in_flight, max_downloads_per_hour - completed_last_hour - in_flight)`. Unclaimed jobs
  stay `queued`, are never failed, and resume automatically as the rolling window frees budget; the pool
  logs `download_budget_spent` (`completed_last_hour`, `in_flight`, `max_downloads_per_hour`, `concurrency`,
  `poll_interval_s`) while it waits. `paused` and `VIBARR_QUIET_HOURS` behave as before.
- `python -m vibarr.cli sweep` uses the same shared helper (`download.download_claim_budget`) and never
  claims a batch larger than the remaining budget (19 completed + limit 20 + concurrency 2 → 1 claim).
- `storage.atomic_write` writes through a unique `<target>.<random>.part` temp name in the target's
  directory (still ending `.part`, so orphan `.part` cleanup still finds it) and removes the temp on
  failure; two concurrent downloads of the same artist can no longer collide on one `tvshow.nfo.part`
  (`FileNotFoundError`).
- A show-level sidecar write failure (`tvshow.nfo`, `poster.jpg`, `fanart.jpg`, `Season 01/Season01.jpg`)
  is logged as `show_sidecar_failed` and no longer fails the downloaded-video job; per-video episode NFO
  failures still fail the video job. The next download for the artist or `nfo-refresh` repairs the sidecar.

### Added

- `GET /`, `GET /ui` and `GET /ui/` redirect (307) to `/ui/library`, so the Unraid WebUI button and a bare
  `host:port` land on the Library page; `/docs`, `/openapi.json` and `/api/*` are unchanged.
- `tests/test_ui_root_redirect.py`; pool hard-cap, CLI boundary, pause-stops-claims, concurrent-write and
  sidecar-failure tests; `docs/DECISIONS.md` entries 51–53.

### Changed

- `unraid/vibarr.xml` `<WebUI>` now points at `http://[IP]:[PORT:8484]/ui/library`; README and
  `docs/troubleshooting.md` name `/ui/library` as the start page and note the HTTP Basic login (`vibarr`
  with `VIBARR_UI_PASSWORD` when set).
- No environment variable, default, database schema, output layout, naming, NFO content or dependency
  changed.

## [0.7.0] — 2026-12-19

### Added

- New `VIBARR_NFO_PROFILE` value `plex-series`: the music-videos share (`VIBARR_MUSICVIDEOS_DIR`, global and
  symlink placements) is written as a Plex TV library — one show folder per artist, `Season 01`, episodes named
  `<Artist> - S01E01 - <Song>.mp4`, `tvshow.nfo` (`<tvshow>`), per-episode `<episode stem>.nfo`
  (`<episodedetails>`), show art (`poster.jpg`, `fanart.jpg`), `Season 01/Season01.jpg` and the episode thumb
  `<episode stem>.jpg` — for a **TV Shows**-type Plex library with Plex's first-party **Plex NFO Series** agent
  (`tv.plex.agents.nfo.series`, PMS ≥ 1.43.1). `kodi` stays the default; the `plex` movie profile and inline
  placement are byte-for-byte unchanged.
- Persisted Season 01 episode numbers: migration `0003_episode_numbers.sql` adds `video.episode_number` (nullable,
  unique per artist) and numbers every already-placed video in deterministic order (publish date ascending,
  undated last, tie-break `video_id`). A number is never renumbered; a new video appends the next free number; an
  artist rename keeps it.
- `python -m vibarr.cli upgrade-share`: idempotent one-way upgrade that moves an existing v0.6.x share tree into
  the series layout in place (media moved, never rewritten; `.info.json`/`.description` renamed; episode NFO +
  art, `tvshow.nfo`, show/season art written; superseded old-stem `.nfo`/`.jpg`/`-fanart.jpg`/`-thumb.jpg`
  removed; `video.path` and episode numbers persisted), refuses paths outside the share (`outside`), reports a
  collision as `conflicts` without overwriting, leaves a missing video untouched (`missing`), prints one JSON line
  (`checked/moved/unchanged/missing/outside/conflicts/sidecars_removed`), runs without a job row or network.
- Plex setup runbook in `docs/plex-integration.md` §6: library type (`TV Shows`), agent (`Plex NFO Series`),
  folder (`/media/MusicVideos`), replacing (deleting) the old Movies-type Music Videos library, setting
  `VIBARR_PLEX_VIDEO_SECTION_ID` to the new section id, a verify checklist, limitations and rollback.

### Changed

- `nfo-refresh` under `plex-series` rewrites the series sidecar set idempotently (`written: 0` on a second run) and
  refuses to run on a share that is still flat (run `upgrade-share` first); the CLI reports a maintenance failure
  as one JSON error line on stderr with exit code 1.
- `resolve_target` / `dry_run` preview the series episode path from the persisted episode number (or the next free
  number for an unplaced video); `dry_run` still writes nothing.
- `.env.example`, the Unraid template descriptions, README and `docs/operations.md` / `docs/troubleshooting.md` /
  `docs/DECISIONS.md` (entry 50) document the new profile value and command.

### Notes

- Episode numbers are assigned only to placed videos (`downloaded`/`unlinked` with a path); unplaced rows keep
  `NULL`. Gaps are possible (e.g. after a reported collision) and Plex tolerates them. The season is always 1.
- The show `<uniqueid>` is the MusicBrainz artist id when known, else `<uniqueid type="vibarr">vibarr-artist-<artist_id></uniqueid>`;
  the episode `<uniqueid type="vibarr">` is the YouTube video id. Plex's episode tag table lists neither
  `<showtitle>` nor `<uniqueid>`; both are written (community evidence, Plex staff "docs may omit tags for brevity")
  and flagged as owner-verified-only in `docs/plex-integration.md` §6.7.
- `upgrade-share` is one-way: back up `/config` and the share before running it. `rename-share` is unchanged; the
  old `plex` movie profile and its library remain for rollback.
- The team did not touch Plex: the runbook is the owner's post-deploy step.

## [0.6.1] — 2026-12-19

### Fixed

- The image now bundles yt-dlp's EJS challenge-solver scripts: `yt-dlp-ejs==0.9.0` is installed alongside
  `yt-dlp==2026.12.06` in `/opt/venv`. Without them yt-dlp 2026.12.06 cannot solve YouTube's `n` challenge —
  downloads failed with `n challenge solving failed` and Vibarr recorded `no_stream` (`Requested format is not
  available`) after its attempts; installing `yt-dlp-ejs` 0.9.0 into the running v0.6.0 container made the same
  re-downloads succeed.

### Changed

- The CI `build` job asserts the built image carries the solver (`importlib.metadata.version('yt-dlp-ejs') ==
  '0.9.0'`, `import yt_dlp_ejs`, `yt_dlp_ejs.version == '0.9.0'`, the `lib`/`core` solver callables,
  `'yt_dlp_ejs' in yt_dlp.dependencies.available_dependencies`) and that `deno --version` reports 2.9.8. The
  existing `/api/health`, uid-1000 and 400 MB image-size checks are unchanged.
- `tests/test_packaging.py` asserts the Dockerfile pins (`yt-dlp==2026.12.06`, `yt-dlp-ejs==0.9.0`, Deno 2.9.8,
  the bgutil commit), the CI guard step and the `THIRD_PARTY_NOTICES.md` entry.

### Notes

- No application behaviour change: yt-dlp, Deno 2.9.8, the bgutil plugin commit, env vars, DB schema, naming/NFO
  behaviour and Plex settings are unchanged. Only the release version string moved (0.6.1).
- `yt-dlp[default]==2026.12.06` would have installed `yt-dlp-ejs==0.9.0` plus seven other distributions (two
  unpinned); the explicit pin keeps the image minimal and makes the solver version visible (`docs/DECISIONS.md` 49).
- `python -m vibarr.cli upgrade-ytdlp` installs only yt-dlp into `<config>/tools` and carries no solver.

## [0.6.0] — 2026-12-19

### Added

- `python -m vibarr.cli rename-share`: idempotent upgrade command that renames obtained files under
  `VIBARR_MUSICVIDEOS_DIR` whose name ends in a Plex music-video type token (`-video`, …) to the tokenless share name,
  renames their same-stem sidecars (`.nfo`, `.jpg`, `-fanart.jpg`, `-thumb.jpg`, `.description`, `.info.json`), updates
  `video.path`, refuses paths outside the share (`outside`), reports a collision as `conflicts` without overwriting,
  leaves a missing video's sidecars alone, never touches media content, prints one JSON line
  (`checked/renamed/unchanged/missing/outside/conflicts`) and runs without a job row or network.

### Changed

- Files stored under `VIBARR_MUSICVIDEOS_DIR` (global mode and the stored file in symlink mode) are named
  `<Artist> - <Song>.<ext>` with **no** Plex music-video type token — a Movies-type Music Videos library (Plex NFO
  Movie) treats a trailing `-video` as a local-extra suffix and attached the file as an extra (or dropped it) instead
  of showing it as a library item. No content type emits `-video` or a Plex Movies local-extra suffix in the share;
  the type stays in the NFO and tags. NFO and Plex artwork stems follow the new name; `VIBARR_NFO_PROFILE` behaviour is
  unchanged.
- Inline-mode filenames and the symlink names in album folders are byte-for-byte unchanged (they keep `-video`).
- The `file_placed` event's `token` and the dry-run plan's `token` are `""` for share placements.

### Notes

- `naming.sanitise` still preserves `-`, so a song title that literally ends in a type token keeps it; `rename-share`
  treats a file whose name already equals the canonical share name as `unchanged`.
- `rename-share` renames only files inside `VIBARR_MUSICVIDEOS_DIR`; symlink-mode links in album folders are not
  repointed (relink or re-place them). The rename has no reverse command.
- Plex's *Local Files for Movie Trailers and Extras* lists eight movie extra suffixes and does not name `-video`; the
  trailing-`-video` drop in a movie library is forum-reported and was verified live against Plex Media Server 1.43.6.

## [0.5.0] — 2026-12-19

### Added

- Plex metadata for the Music Videos library: new `VIBARR_NFO_PROFILE` (`kodi` default | `plex`). With `plex`, every
  video stored under `VIBARR_MUSICVIDEOS_DIR` gets a Kodi `<movie>`-schema `<stem>.nfo` (title/originaltitle/plot/
  premiered/year/genre/studio/director, `<set><name>` = artist, `<uniqueid type="vibarr">` = the YouTube id) and Plex's
  documented per-file local artwork (`<stem>.jpg` poster, `<stem>-fanart.jpg` background). Inline-placed files keep the
  Kodi `<musicvideo>` NFO. Plex's first-party **Plex NFO Movie** agent (`tv.plex.agents.nfo.movie`, PMS ≥ 1.43.1) reads
  the sidecars once selected for the library.
- `python -m vibarr.cli nfo-refresh`: idempotent backfill that rewrites NFO + artwork for obtained videos in the
  music-videos share (JSON summary: checked/written/unchanged/missing/skipped_outside); never re-downloads, never touches
  media files, refuses paths outside the share.
- Optional `VIBARR_PLEX_VIDEO_SECTION_ID`: after a batch that placed videos, the existing Plex refresh flow also scans
  that section (same debounce window; failures land in the existing Plex banner/events and metrics).

### Notes

- `<year>` is written alongside `<premiered>`; Plex's documented movie tag table lists only `<premiered>`.
- The artist appears as a Plex collection only when the library's automatic-collection setting is enabled.
- Plex has no music-video NFO support; `tv.plex.agents.nfo.music` covers artist/album NFO only.

## [0.4.0] — 2026-12-19

### Added

- Problems page `/ui/problems` (nav **Problems**): `?view=failed` (default) lists failed downloads with thumbnail, title,
  artist/album, error-class badge, message, failed-at and failure count; `?view=ignored` lists ignored videos with their
  previous error class and ignored-at. Filter by artist and error class; **Retry**, **Ignore**, **Unignore** per row
  (forms redirect back preserving the view and filters). No bulk actions.
- Video API actions `POST /api/videos/{video_id}/retry`, `/ignore`, `/unignore`; the video payload gains
  `error_message`, `failed_at`, `failure_count`, `ignored_at`; `status=ignored` is accepted by `/api/videos` and
  reported by `/api/stats` and `/metrics`.
- Migration 0002: `video` is rebuilt so `status` may be `ignored` and the failure fields exist.

### Changed

- A failed download is **no longer retried automatically**: no sweep, check-now or re-discovery re-enqueues it — it waits
  on the Problems page until you Retry or Ignore. A video's success clears its failure fields.
- Re-discovery preserves `failed` and `ignored` video rows (in addition to `unlinked`).

### Fixed

- Cancelling a failed video's dead job no longer flips the video back to `discovered`.

## [0.3.0] — 2026-12-19

### Added

- Read-only Library browse page: `/ui/library` lists every artist with "N of M obtained", a progress bar and a failed
  badge, with a name search (`?q=`); `/ui/library/{artist_id}` lists that artist's known music videos with thumbnail,
  title (linked to YouTube), album, year, duration, content type and an Obtained badge (quality/size/path) or Not
  obtained with its library state. New **Library** nav link.
- Library API: `GET /api/library/artists?q=` and `GET /api/library/artists/{artist_id}` (read-only, `X-Api-Key`), backed
  by the shared known/obtained vocabulary in `vibarr/library.py`.

### Fixed

- A re-discovery no longer resets an `unlinked` video row back to `discovered` (its placed file stays "obtained").

## [0.2.0] — 2026-12-15

### Added

- Optional PO-token support through an external bgutil HTTP provider: new `VIBARR_POT_PROVIDER_URL` (default
  empty, validated `http(s)` URL). When set, every yt-dlp invocation — the first attempt and the `tv_embedded`
  bot-check retry — carries `--extractor-args youtubepot-bgutilhttp:base_url=<url>`, alongside the existing
  `youtube:player_client=…` flag. When empty, `youtubepot-bgutilhttp:disable=true` is passed so the bundled plugin
  never probes `127.0.0.1:4416`.
- The image now bundles a pinned JS runtime (Deno 2.9.8 at `/usr/local/bin/deno`, from
  `denoland/deno:bin-2.9.8`) and the pinned GPL-3.0 `bgutil-ytdlp-pot-provider` 2.0.2 yt-dlp plugin (bbilly1
  fork commit `9b8f5e8`, the source that provides the `disable` option), installed as an external dependency in
  `/opt/venv` only. See `THIRD_PARTY_NOTICES.md`; the Vibarr source remains MIT.
- `HOME=/tmp` and `DENO_DIR=/tmp/deno` in the runtime image so the dropped uid can write Deno's cache under a
  read-only rootfs. Docs: README configuration table and bot-check notes, `.env.example`, `docs/operations.md`
  §2, `docs/DECISIONS.md` §39, `docs/troubleshooting.md`, Unraid template `VIBARR_POT_PROVIDER_URL` field.
- Bot-check help text now names `VIBARR_POT_PROVIDER_URL` first.

### Notes

- `yt-dlp-ejs` is not bundled; the JS runtime is detected by yt-dlp (`JS runtimes: deno-2.9.8`) and the bgutil
  HTTP PO-token flow does not use EJS.
- On `yt-dlp==2026.12.06` the `tv_embedded` client name was removed upstream (yt-dlp logs `Skipping unsupported
  client "tv_embedded"` and uses its defaults); the fallback flag is kept for behavioural stability.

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

[0.7.0]: https://github.com/passivedesign/vibarr/releases/tag/v0.7.0
[0.6.1]: https://github.com/passivedesign/vibarr/releases/tag/v0.6.1
[0.6.0]: https://github.com/passivedesign/vibarr/releases/tag/v0.6.0
[0.5.0]: https://github.com/passivedesign/vibarr/releases/tag/v0.5.0
[0.4.0]: https://github.com/passivedesign/vibarr/releases/tag/v0.4.0
[0.3.0]: https://github.com/passivedesign/vibarr/releases/tag/v0.3.0
[0.2.0]: https://github.com/passivedesign/vibarr/releases/tag/v0.2.0
[0.1.0]: https://github.com/passivedesign/vibarr/releases/tag/v0.1.0
[0.1.1]: https://github.com/passivedesign/vibarr/releases/tag/v0.1.1
