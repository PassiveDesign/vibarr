# Decisions

Why Vibarr works the way it does. This is the public mirror of the build plan's assumptions: the choices that
were open, what was decided, and what it costs. The three decisions the brief settled are not revisited here
(inline placement by default, IMVDb optional and off, Lidarr read-only).

---

## Scope and shape

1. **One container, one process.** FastAPI serves the UI and API; a worker thread and a download pool drain the
   job queue; APScheduler holds two jobs. No message broker, no separate worker image, no `docker compose` stack
   beyond the one service. Costs: the web process and the downloader share a lifecycle, so a crash takes both
   down — acceptable because the queue is in SQLite and every job is resumable.

2. **SQLite with numbered SQL migrations, no ORM and no alembic.** Forward-only, one transaction per file,
   idempotent on re-run. Alembic on SQLite turns almost every change into a table rebuild; the schema here is
   small and append-only. Costs: hand-written DDL, and a schema change in a future version must be written as a
   table-rebuild migration by hand.

3. **Python 3.12 in the image and in CI**, even when a development host runs newer. Pins are exact
   (`fastapi==0.165.2`, `httpx==0.29.0`, `pydantic==2.14.4`, `ytmusicapi==1.12.4`, …) because the FastAPI
   `[standard]` extra would otherwise pull two incompatible httpx majors.

4. **`mypy --strict` plus `disallow_any_explicit`.** `--strict` alone does not reject a written-out `Any`, and
   the constraint is "no `Any` in public signatures" — the extra flag is what actually enforces it. Parsed vendor
   JSON is typed as `object` and narrowed, never annotated `Any`.

---

## Idempotency and file safety

5. **Temp file + atomic rename, in the target directory.** Every file — video, NFO, artwork — is written to a
   unique `.vibarr-<random>.part` beside its final path, fsynced, renamed, then the directory is fsynced. A crash
   leaves a temp file, never a truncated video. Cross-filesystem moves are safe because the temp always sits next
   to its final path.

6. **"Partial files cleaned on start" means two different things, deliberately.** Orphaned `.vibarr-*.part`
   temps older than one hour in the music and music-video trees are removed (a younger one may belong to a
   placement still running in another process); other `*.part` names are left alone. An in-flight `.part`
   **inside** `.staging` is kept, because that is what makes a mid-queue restart resume instead of re-download.
   Staging entries older than seven days are swept. Without the split, the two requirements would contradict
   each other.

7. **Deletion is opt-in and confined to files Vibarr created.** Only two categories may ever be removed: files
   inside the music-video tree (which Vibarr owns), and temps carrying Vibarr's marked name
   (`.vibarr-<8 characters>.part`) anywhere. A placed video inside an album directory is only deleted as part of
   a relink you asked for. Every removal — including a refusal — is logged with its inputs. Since v0.9.0 the
   track-match rule also deletes, in the music-video tree only, plus the video's own album-folder link in
   `symlink` mode (see 78).

8. **Every naming or placement decision writes an audit row** with the inputs that produced it: mode, video id,
   track id, the exact track prefix reused, song title, content type, token, final path, `job_id`. "Why is this
   file named this?" is answerable from the database alone.

9. **Lidarr is never written to.** Unmatched videos never create Lidarr entries; the artist list is imported and
   the library is left alone.

---

## Naming and placement

10. **Inline reuses the exact track filename; it never re-derives one from a template.** Plex requires the video
    name to start with the *exact* track filename stem. Re-deriving from Lidarr's rename scheme would drift the
    moment the operator changes the template. Costs: an artist whose tracks are renamed after placement needs a
    relink.

11. **The 200-character cap truncates only the descriptive part.** The track prefix and the type token are
    load-bearing (one for Plex's association, one for the content-type contract), so they are never cut. Since
    v0.6.0 the music-videos share omits the token entirely (the cap is measured without it); inline names still
    never truncate it — see 48.

12. **Unmatched videos are placed in the global layout and marked `unlinked`.** Skipping them would lose them;
    guessing a track would misname them. A human relink moves the file inline afterwards, under the same atomic
    rule, with both paths logged. Since v0.9.0 this applies with `VIBARR_REQUIRE_TRACK_MATCH=false`, or when the
   title and duration match but the confidence is too low to link.

13. **`poster.jpg` / `fanart.jpg` are only written into Vibarr-owned artist folders**, never into album
    directories, where those exact filenames are what Plex and Lidarr already use for the album's own art.

14. **`symlink` mode ships but is not the default and is not verified on Plex.** Symlink following depends on the
    server platform; `inline` is the brief's default and `global` is the documented fallback for read-only music
    shares.

15. **Content-type detection only affects naming.** It reads the upload title (`interview`, `behind the scenes`,
    `concert`/`live at`, `lyric`); the scoring penalties are a separate, independent mechanism.

---

## Discovery and scoring

16. **The video type comes from two calls, not one.** YouTube Music's artist page does not carry `videoType` on
    its video shelf; the working chain is `get_artist → videos.browseId → get_playlist(browseId)` and the type
    lives on the playlist rows. `OMV` is the official source; `ATV` (audio-only) and `UGC` are skipped.

17. **View counts are joined from the shelf row.** The playlist rows return `views = None`, but the artist shelf
    rows carry `"358M"`-style strings. The adapter joins on `videoId` and normalises K/M/B to an integer, or
    leaves it NULL when unknown. This keeps the views signal alive on the dominant source.

18. **Scoring is pure and reproducible.** Weights and thresholds are configuration, the artist's median view
    count is computed by the caller over the whole sweep batch (median of the lower half, requiring at least
    three rows with known views), and every score is recomputable from stored candidate rows alone. A score that
    cannot be explained from the stored signals is a bug.

19. **The maximum raw score is 105, clamped to 100.** Source 40 + channel role 20 + official marker 15 +
    duration 20 + year 5 + views 5. The brief's scale is 0–100; clamping preserves it while the auto-accept band
    still requires catalogue-grade signals.

20. **Uncertainty goes to a human, never to an automatic wrong answer.** Below the match confidence floor, a
    video is stored `unlinked` rather than attached to a track. A candidate whose channel was only inferred by
    search can never auto-accept until the channel is approved.

21. **IMVDb is off by default.** Its search API is retired and v1 is being replaced, so entity ids come from an
    operator-supplied CSV and nothing is required for the product to work.

---

## Downloads

22. **The yt-dlp format selector asks for AVC/AAC and never transcodes.** `bv*[vcodec^=avc1][height<=1080] +
    ba[acodec^=mp4a]` with a `b[ext=mp4]` fallback. If a file must be transcoded to be usable, the job fails with
    `no_stream` instead — transcoding is an explicit non-goal.

23. **Faststart is guaranteed by a post-step, not by a yt-dlp flag.** `--merge-output-format` is ignored when no
    merge happens and `--remux-video` only fires on a container change; a single-format download gets no ffmpeg
    pass at all. Vibarr parses the MP4 boxes itself and, when `moov` is not first, remuxes losslessly with
    `-movflags +faststart`.

24. **`--cookies` gets a copy, never the read-only mount.** yt-dlp writes the jar back to the file it reads, so
    each job copies the jar to a `0600` file under `/config` and passes that. Neither path is ever logged.

25. **`bot_check` retries exactly once, with a different player client — never with the same one.** The job
    policy still refuses to retry it (three attempts of the same client only deepen the block), but a single
    retry with `--extractor-args youtube:player_client=tv_embedded` is a genuinely different request: the
    embedded client answered without cookies on a live egress and still exposed `avc1` up to 1080p plus `mp4a`
    — the brief's formats — so the fallback costs no quality. `VIBARR_YTDLP_PLAYER_CLIENT` sets the policy:
    `auto` (default) = plain client, then that one fallback; any explicit client name = always that client and
    no fallback, so a wrong pin fails visibly instead of being papered over. A second bot check ends the job.

26. **Pacing is deliberately conservative**: `VIBARR_CONCURRENCY` processes (1–4), a rolling hourly cap, optional
    quiet hours, all enforced before a job is claimed.

---

## Plex

27. **A scan and a metadata refresh are both required.** Plex's own documentation says a new local video is not
    attached to an artist until that artist is refreshed; a library scan only indexes files. Vibarr does the
    partial scan by artist directory and then the item refresh by `ratingKey` — and the item refresh is a
    **`PUT`**, not a `GET`: the build plan assumed `GET` (findings §4c listed it as unverified), the probe
    against a live server answered `404` for `GET` and `200` for `PUT`, and the client sends `PUT`.

28. **Debounce is two-level.** One scan+refresh per artist per 10 minutes, and one library-wide operation per
    hour: the artist listing used to resolve `ratingKey` is cached for an hour, and a library-wide scan is only
    issued when no per-artist directory can be named. Both timestamps live in the `setting` table, so a restart
    does not reset them.

29. **The Plex token travels in a header, never in a URL**, so it cannot leak through request logging — even
    though Plex accepts both forms.

30. **Refresh failures are shown, not fatal.** Every failure is an `event kind='plex_refresh'` row, a banner on
    `/ui/settings`, and a counter on `/metrics`. A completed download batch is never rolled back because Plex was
    unreachable.

---

## Operations

31. **Ownership is an in-process drop** (`VIBARR_PUID`/`VIBARR_PGID`): the container starts as root only to take
    ownership of `/config` and then drops to the configured ids. The music shares are never re-permissioned —
    that is the operator's library, and Unraid's default share permissions already let `99:100` write them.

32. **Authentication is deliberately minimal.** `/api/health` is exempt (the container healthcheck needs it and it
    leaks nothing beyond status/version); every other `/api/*` and `/metrics` requires `X-Api-Key`; `/ui/*`
    requires HTTP Basic only when `VIBARR_UI_PASSWORD` is set, because the product is a LAN appliance and many
    operators front it with their own reverse proxy.

33. **Notifications are four and only four.** Batch finished, first failure per artist, bot check, disk low. Each
    is debounced; none carries a secret. More alerts would be noise, and a home media tool that cries wolf gets
    muted.

34. **No telemetry.** `/metrics` is a pull endpoint over the local database with a fixed label vocabulary. Nothing
    is pushed anywhere, ever.

35. **The UI is server-rendered Jinja with one CSS file.** No Node toolchain, no build step, nothing to keep
    patched in the image.

36. **The dry-run page is a first-class safety feature, not a debug view.** It prints the exact filename and
    absolute path for every pending video in every mode, computed by the same function the writer calls, so it
    cannot drift from reality.

37. **The Unraid template uses generic Unraid defaults.** `/mnt/user/Music` and `/mnt/user/Media/MusicVideos` are
    starting points, not one operator's layout; the music path must be overridden to match Lidarr's root folder,
    which is the same path-parity rule the container needs.

38. **The GHCR package is public, and that is a one-time operator action.** Publishing works with the workflow's
    `GITHUB_TOKEN`, but flipping a package's visibility is not something that token can do (it needs the UI or a
    classic PAT).

---

## PO tokens

39. **PO tokens come from an external bgutil HTTP provider, never from Vibarr.** `VIBARR_POT_PROVIDER_URL`
    (default empty) is validated like every other URL setting and, when set, every yt-dlp invocation — first
    attempt and the `tv_embedded` bot-check retry — carries `--extractor-args
    youtubepot-bgutilhttp:base_url=<url>` alongside the optional `youtube:player_client=…` flag (yt-dlp accepts
    one `--extractor-args` per extractor namespace). When empty, Vibarr passes
    `youtubepot-bgutilhttp:disable=true` so the bundled plugin never probes `127.0.0.1:4416`. The image bundles
    `bgutil-ytdlp-pot-provider` 2.0.2 from the bbilly1 fork commit `9b8f5e8` rather than upstream PyPI 2.0.2,
    because upstream 2.0.2 has no `disable` option (research findings §0.1/§1.3) and would silently default to
    the loopback provider. The plugin is GPL-3.0 and installed as an external dependency into `/opt/venv` only:
    nothing is copied into or linked into the MIT tree (`THIRD_PARTY_NOTICES.md`). Deno 2.9.8 is copied from
    the official `denoland/deno:bin-2.9.8` image to `/usr/local/bin/deno`; `HOME=/tmp` and `DENO_DIR=/tmp/deno`
    give the dropped uid a writable cache. `yt-dlp-ejs` was not bundled before v0.6.1 (it lives in yt-dlp's `default`
    extra); the JS runtime is listed by yt-dlp and the PO-token flow does not depend on EJS — since
    v0.6.1 the image pins it explicitly, see 49. The `tv_embedded` fallback is preserved as behaviour even though yt-dlp 2026.12.06 removed that
    client. Image size note per A9: local `docker image inspect` could not be run in the coder environment
    (docker commands are denied there); the post-Deno size is enforced by the CI image-size budget and the CI
    build result is recorded in the release handoff.

---

## Library

40. **"Known" and "obtained" are one vocabulary, defined once.** `vibarr/library.py` holds both the SQL fragments the
    API/UI queries use and the Python row helpers — a video row is **known** when `decision <> 'rejected'` (NULL decision
    included, i.e. every pending row) or its status is `downloaded`/`unlinked`, and **obtained** when its status is
    `downloaded`/`unlinked` **and** `path` is non-empty (`unlinked` is obtained: the file is on disk in the global layout, it
    just has no track link). Rejected candidates are hidden (owner decision 5A) except any row that is obtained. `library_state`
    maps the statuses to `obtained | pending | failed | ignored`. **Re-discovery preserves `unlinked`** (and, from v0.4.0,
    `failed` and `ignored`): `discovery._persist` keeps those rows' status and decision — before v0.3.0 a re-scan reset an
    `unlinked` row to `discovered` and lost the fact that a file was already placed.

---

## Problems

41. **Migration 0002 rebuilds `video` instead of bending `skipped`.** SQLite cannot edit a CHECK constraint, so the
    table is rebuilt in one transaction: every existing column, constraint, default and row is carried across (`INSERT …
    SELECT`), `status` gains `'ignored'`, and `error_message`, `failed_at`, `ignored_at`, `failure_count` are added. No
    table references `video` by foreign key (asserted by a test), so the `DROP`/`RENAME` is safe; the three indexes are
    recreated. Storing "ignored" in the unused `skipped` status was rejected: it would conflate an operator's intent with a
    policy skip and make the ignore reversible only by guesswork. Forward-only — restoring a pre-0002 database means
    restoring a backup, not running a down-migration (not provided).
42. **`ignored` is an explicit status, not a flag.** A video is `ignored` only while the operator has ignored it;
    **Ignore** cancels any *queued* download job first, keeps `error_class`/`error_message`/`failed_at` as history, and is
    refused while `downloading` (cancel the job first) or once obtained. **Unignore** returns it to `discovered`;
    **Retry** (from `failed` or `ignored`) queues a fresh download job at priority 1, clears every failure/ignore field and
    approves a still-undecided video (and its pending candidate row). Both retry paths (video endpoint and queue job
    retry) share `download.mark_retry_state`, and cancelling a dead job no longer flips a failed video back to `discovered`.
    Re-discovery preserves `failed` and `ignored` alongside `unlinked`.
43. **A failed download is terminal until a human acts.** `downloadable_videos` no longer selects `failed` (owner
    decision 4A), so no sweep, `POST /api/queue/sweep`, nightly cron or re-discovery re-enqueues a failed video. The job
    state machine is unchanged: a job that failed with a retryable error class may still use its own remaining attempts
    before it is marked `dead`; once dead and the video `failed`, only an explicit Retry restarts it. `failure_count`
    counts the failed attempts; a successful download clears `error_class`, `error_message`, `failed_at`, `ignored_at` and
    resets `failure_count` to 0.


---

## Plex metadata

44. **The Music Videos library gets its metadata from Plex's first-party NFO Movie agent, not a plugin.** With
    `VIBARR_NFO_PROFILE=plex`, files stored under `VIBARR_MUSICVIDEOS_DIR` (global/symlink layout) receive a Kodi-valid
    `<movie>` NFO at the existing `<stem>.nfo` path plus Plex's documented per-file artwork names; inline files keep the
    `<musicvideo>` NFO unchanged (owner decision 2B). No custom agent/scanner bundle, no Plex writes: the owner selects
    **Plex NFO Movie** for the library once (PMS ≥ 1.43.1) and refreshes (research findings §1.1–§1.2).
45. **Mapping notes that differ from a naive reading of Kodi.** `<title>` is the song title, `<originaltitle>` the raw
    upload title, `<premiered>` and `<year>` are both written (Plex's documented movie tag table names `<premiered>` only —
    findings §1.3), `<genre>` is the content-type genre plus "Music Video", `<set><name>` is the artist (a Plex collection
    only when the library's automatic-collection setting allows it — findings §1.5), and the single
    `<uniqueid type="vibarr" default="true">` carries the YouTube video id: Plex builds its GUID as
    `tv.plex.agents.nfo.movie://movie/vibarr_<video_id>` from the documented `type`+value rule (findings §1.4). No second
    uniqueid is written because the research found no Plex-recognised type for YouTube ids; whether Plex matches on a custom
    type is a live check for the owner (OQ3). Empty elements are omitted rather than written blank.
46. **Artwork uses Plex's stem-keyed shared-folder names and deletes nothing.** `<stem>.jpg` (poster) and
    `<stem>-fanart.jpg` (background) are the documented per-file selectors for several videos in one artist folder
    (findings §2.2); `<stem>-thumb.jpg` is a Kodi name and folder-level `poster.jpg`/`fanart.jpg` are documented only for
    per-movie folders (findings §2.5), so the plex profile writes neither. Files written by earlier releases are left in
    place — ownership is ambiguous and deletion is opt-in in this codebase — and the docs tell the owner to delete a folder
    `poster.jpg` if Plex shows it for every item (OQ5).
47. **`nfo-refresh` backfills the share, idempotently and without the network.** It rewrites sidecars only for obtained
    videos whose recorded path is inside `VIBARR_MUSICVIDEOS_DIR` (paths outside it are counted as `skipped_outside` and
    refused), compares bytes before writing so a second run reports `written: 0`, never touches media, audio or `.info.json`
    files, makes no IMVDb lookup, ignores `VIBARR_WRITE_NFO`, and prints one JSON summary line
    (`checked/written/unchanged/missing/skipped_outside`). It runs as a maintenance command with no job row (like `migrate`
    and `upgrade-ytdlp`), so no `job.type` migration is needed. The optional section refresh
    (`VIBARR_PLEX_VIDEO_SECTION_ID`) is one section-level scan per `VIBARR_PLEX_REFRESH_LIBRARY_DEBOUNCE_S` window, recorded
    as a normal `plex_refresh` event so the existing banner and counters cover it.
48. **Music-videos-share filenames carry no Plex type token; inline names keep it.** Plex's Movies-type scanner
    treats a trailing music-video type token as a local-extra suffix, so a `…-video.mp4` in a Movies-type Music
    Videos library is attached as an extra of a main movie or not indexed at all (forum evidence S8/S9 —
    findings §V4-1.3 — plus the v0.5.0→v0.6.0 diagnosis's live tests 1–4; note Plex's *Local Files for Movie
    Trailers and Extras* lists eight movie extra suffixes and does **not** name `-video`, while *Adding Local
    Artist and Music Videos* lists the six music-video type tokens, defaults the omitted token to `-video`, and its
    own global-folder examples are tokenless — findings §V4-1.1–§V4-1.2). Chosen format: `<Artist> - <Song>.<ext>`
    for every file under `VIBARR_MUSICVIDEOS_DIR` (global mode and the stored file in symlink mode), built by
    `naming.global_filename` with no token for every content type — the content type is carried in the NFO
    (`<genre>`, `<originaltitle>`) and the embedded tags only; a share filename never uses `-video` or any Movies
    local-extra suffix. `sanitise`, the 200-cap (now measured without a token) and a placement whose
    target belongs to another video is refused (entry 61) — `naming.py` still has no version/counter suffix.
    Inline names and symlink names in album folders are byte-for-byte unchanged and keep their token. The
    `file_placed` event's `token` and the dry-run plan's `token` are `""` for share placements (the trailing token
    of the final path/filename). `rename-share` (`vibarr/rename.py`, `python -m vibarr.cli rename-share`) upgrades
    existing files: it renames obtained rows under the share whose stem ends in any of the six music-video type
    tokens (case-sensitive) to the tokenless name, renames the same-stem sidecars (`.nfo`, `.jpg`, `-fanart.jpg`,
    `-thumb.jpg`, `.description`, `.info.json`), updates `video.path`, refuses outside paths (`outside`), counts
    already-plain names `unchanged`, reports a collision as `conflicts` and leaves file, sidecars and row untouched
    (never overwrites), leaves a missing video's sidecars alone (`missing`), prints one JSON line
    (`checked/renamed/unchanged/missing/outside/conflicts`), returns 0 after a completed pass, is idempotent, and
    runs without a job row or network. Edge cases recorded: a song title that literally ends in a type token is kept
    as typed by `sanitise` and `rename-share` treats a file whose name equals the canonical share name as unchanged;
    symlink-mode inline links are not repointed (paths outside the share are never touched).


## Image packaging

49. **The image pins `yt-dlp-ejs` 0.9.0 next to yt-dlp 2026.12.06 instead of using `yt-dlp[default]`.** yt-dlp 2026.12.06 solves YouTube's `n` challenge with external EJS scripts, and bare `yt-dlp==2026.12.06` has `dependencies = []` — so the v0.6.0 image shipped without them, and on a live v0.6.0 test (2026-12-19) both re-downloads failed `no_stream` with `n challenge solving failed … challenge solver script distribution installed … yt-dlp/yt-dlp/wiki/EJS`; installing `yt-dlp-ejs` 0.9.0 into the running container fixed both. yt-dlp 2026.12.06's `default` extra pins `yt-dlp-ejs==0.9.0` too (research findings §1.1), and its built-in EJS provider accepts only the vendored version's scripts — a major.minor match plus a SHA3-512 hash gate, `vendor.VERSION = '0.9.0'` (findings §2.3) — so the solver version is not a free choice. Chosen: keep `yt-dlp==2026.12.06` and add an explicit `yt-dlp-ejs==0.9.0` to the same `pip install` (findings §1.1/§5). `yt-dlp[default]` would also pull seven other distributions — `brotli`/`brotlicffi`, `certifi`, `mutagen`, `pycryptodomex`, `requests`, `urllib3`, `websockets`, two of them unpinned (findings §0.2) — grow the image for nothing Vibarr uses, and hide the solver version behind yt-dlp's own extra so a yt-dlp bump would change it silently (findings §5). Costs: a future yt-dlp bump must move both pins together; the CI `build` job catches a stale solver by asserting inside the built image that `importlib.metadata.version('yt-dlp-ejs') == '0.9.0'`, `yt_dlp_ejs.version == '0.9.0'`, `yt_dlp_ejs.yt.solver.lib`/`core` are callable, `'yt_dlp_ejs' in yt_dlp.dependencies.available_dependencies` (findings §3.1), and that `deno --version` reports 2.9.8; `tests/test_packaging.py` asserts the Dockerfile pins and the CI step offline. `yt-dlp-ejs` 0.9.0 is Unlicense with MIT (astring) and ISC (meriyah) parts, installed unmodified into `/opt/venv` (`THIRD_PARTY_NOTICES.md`; findings §2.1). `upgrade-ytdlp` installs only `yt-dlp` into `<config>/tools` and carries no solver — documented in `docs/operations.md` §7.


---

## Plex series layout

50. **`VIBARR_NFO_PROFILE=plex-series` writes the music-videos share as a Plex TV library — artist = show, music
    video = episode.** One new value on the existing variable; `kodi` stays the default and `plex` (the movie
    profile and its `<movie>` sidecars) is kept for rollback. Layout: `<share>/<sanitised artist>/Season 01/<Artist>
    - S01E01 - <Song>.mp4`, with `tvshow.nfo` (`<tvshow>`), `poster.jpg`, `fanart.jpg`, `Season 01/Season01.jpg`,
    the episode `<episode stem>.nfo` (`<episodedetails>`) and the episode thumb `<episode stem>.jpg` under the show
    folder (findings §V6-0, §V6-2.1, §V6-4; P1/P2/P3). A **TV Shows**-type library with Plex's first-party **Plex
    NFO Series** agent (`tv.plex.agents.nfo.series`, PMS ≥ 1.43.1) is required: Plex cannot change a library's
    type (P4/F11) and mixing movie and TV content under one path mis-matches or ignores files (P2), so the old
    Movies-type Music Videos section is deleted and replaced (findings §V6-5.1); the runbook is
    `docs/plex-integration.md` §6. Mapping choices: show `<title>` = the artist display name while the folder is
    the sanitised name; `<premiered>` = the earliest placed video publish date; genres = `Music Video` plus the
    placed content-type genres in `CONTENT_GENRES` order; exactly one show `<uniqueid>`: `type="musicbrainz"` with
    the artist MBID when known, else `type="vibarr"` `vibarr-artist-<artist_id>`; episode `<uniqueid
    type="vibarr">` = the YouTube video id; episode `<showtitle>`, `<aired>` + `<premiered>` and `<director>` are
    written (Plex's documented episode tag table omits some of these — staff "docs may omit tags for brevity";
    findings §V6-1.4, §V6-6). Artwork rules: show and season images are written only when absent and never
    replaced; episode art and NFOs are byte-compared (`_write_if_changed`); no `-thumb.jpg`, no `-fanart.jpg`, no
    `season.nfo`, no `Season 01/poster.jpg`. Numbered contract: `video.episode_number` (migration `0003`,
    nullable, only placed rows — `status IN ('downloaded','unlinked')` with a path, ordered per artist by
    `(published_at IS NULL OR published_at = ''), published_at, video_id`; partial unique index
    `idx_video_episode`; `BEGIN IMMEDIATE` allocation of `MAX + 1`; never renumbered; an artist rename keeps the
    number with the video; gaps are tolerated). `upgrade-share` is a **sibling** of `rename-share` (not an
    extension), prints the seven JSON keys `checked/moved/unchanged/missing/outside/conflicts/sidecars_removed`,
    removes the superseded old-stem `.nfo`/`.jpg`/`-fanart.jpg`/`-thumb.jpg` (counted in `sidecars_removed`) and
    moves `.info.json`/`.description` to the new stem, is one-way with no reverse command, never overwrites
    (`conflicts`), refuses outside paths (`outside`), leaves missing videos untouched (`missing`) and never rewrites
    media bytes. `nfo-refresh` refuses a still-flat share under `plex-series` (run `upgrade-share` first) and the
    CLI reports a maintenance failure as one JSON error line with exit 1. Unverified Plex items carried (OQ1–OQ8):
    the episode `<showtitle>`/`<uniqueid>` GUID form, the custom show uniqueid type, the *Use local Assets* toggle,
    0-episode show visibility, rescan behaviour (Library Scan / Plex Dance) and the scanner field; the season is
    always 1 with no Specials. Real-Plex visibility is the owner's post-deploy step — the team never touches Plex,
    and the runbook is documentation only.

---

## Download budget, sidecars and GUI entry

51. **The hourly download budget is a hard cap that counts completed downloads in the rolling hour plus
    download jobs in flight, and claims the exact remainder.** `download.download_claim_budget(settings,
    conn, moment=None)` returns `ClaimBudget` whose `allowed` is
    `min(concurrency - in_flight, max_downloads_per_hour - completed_last_hour - in_flight)`, clamped at 0
    (`max_downloads_per_hour <= 0` — unreachable through config, floor 1 — means no hourly budget: free
    slots only). `completed_last_hour` = `downloads_in_last_hour` (existing SQL over `video.downloaded_at`);
    `in_flight` = `download.in_flight_downloads` = `SELECT COUNT(*) FROM job WHERE type = 'download' AND
    state = 'running' AND payload_json LIKE '%"video_id":%'` (entry 67). Both `DownloadPool.run()` and `download.sweep()` call it, so the pool and CLI cannot
    drift; the pool caps claims by free slots, waits on the existing `POLL_INTERVAL_S` (5 s) poll, never
    fails or re-queues jobs, leaves the remainder `queued`, resumes as the window frees and logs
    `download_budget_spent` (fields `completed_last_hour`, `in_flight`, `max_downloads_per_hour`,
    `concurrency`, `poll_interval_s`; throttled to one line per 300 s while it persists). In-flight is the
    DB job row, not the executor future: the claim `UPDATE` is autocommit (`db.py` `isolation_level=None`)
    and `requeue_running` runs only at startup (never from the six-hour tick), resetting any leftover `running`
    rows before the pool starts. 19 completed + 2 free slots at limit 20 → 1 claim (findings §1.1–1.6, §1.10–1.11).
52. **`storage.atomic_write` and `storage.atomic_copy` use a unique `tempfile.mkstemp(prefix=".vibarr-",
    suffix=".part", dir=target.parent)` temp name per write.** Created `O_EXCL` in the target's directory,
    `fchmod`ed to the requested mode, written, `fsync`ed, `os.replace`d and unlinked on any failure. Cleanup and
    the deletion rule match only that marked name (`storage.is_vibarr_part`). `nfo._write_if_changed` is
    unchanged. Inside `nfo.write_series_sidecars` each show-level file (`tvshow.nfo`, `poster.jpg`, `fanart.jpg`,
    `Season 01/Season01.jpg`) is written best-effort and a failure logs `show_sidecar_failed` (`artist_id`,
    `path`, `error_type`, `error`) instead of failing the video job; per-episode NFO/art writes still raise
    (findings §3.1–3.6).
53. **`GET /`, `GET /ui` and `GET /ui/` 307-redirect to `/ui/library` without auth on the redirect
    itself.** One prefix-less `redirect_router` (`include_in_schema=False`) in `vibarr/ui/routes.py`
    declares all three explicit routes, so Starlette's slash toggling never fires and `/docs`, `/redoc`,
    `/openapi.json`, `/api/*`, `/metrics` and every existing `/ui/*` route are untouched; `/ui/library`
    keeps its `Depends(require_ui_auth)`. `unraid/vibarr.xml` `<WebUI>` becomes
    `http://[IP]:[PORT:8484]/ui/library` and README/troubleshooting name `/ui/library` as the start page
    with the Basic-auth note (findings §4.1–4.3).

---

## Content-type screening (v0.8.0)

54. **Owner decision A: only `official_music_video` auto-accepts; every other class and `unmarked`
    that would have auto-accepted is held `pending` with the class stored.** `content.apply_policy`
    maps a scoring band + class + the artist's `content_types` to `(decision, content_type, held)`:
    `rejected` stays rejected, `pending` stays pending, `official_music_video` keeps its band, an
    opt-in-enabled class keeps its band and takes the naming `content_type`, and any other class
    (including `unmarked`) in the `auto` band becomes `pending` (held). Thresholds are unchanged
    (auto 80, review 50); `force_pending` is folded into the band before the policy runs; human
    `approved`/`rejected` decisions are never overridden by re-discovery (`discovery._persist`
    returns `preserved` for `decided_by = 'user'`, findings §1.3) or by re-classification (the
    backfill skips `approved`/`rejected` rows) (findings §1.2–1.3, §2.1–2.4).
55. **The classifier is a pure module, `vibarr/content.py`, with a thirteen-class enum and one
    ordered marker table.** Classes: `official_music_video`, `official_visualizer`,
    `official_lyric`, `official_audio`, `live`, `concert`, `interview`, `behind_the_scenes`,
    `cover`, `remix`, `instrumental`, `karaoke`, `unmarked`. Title rules are first-match-wins in
    table order — interview, behind the scenes, concert (`\bconcert\b` or `live at/from/in/on`),
    live, `acoustic` (→ `live`), session/unplugged, karaoke, instrumental, cover, remix, lyric
    (official lyric video / lyric visualiser / `lyrics?`), visualizer (`official visual` /
    `visuali[sz]er`), audio (`official audio` / bracketed `(audio)` / `audio only`), then the
    official-video variants (`official [hd|4k|animated|music|remastered …] video [remastered]`,
    `clip officiel`, standalone `MV`/`M/V`). A lyric, visualizer, audio or live marker beats a
    bare `official` word; `Official Live Video` is `live`; a bare `official` never qualifies and
    `unofficial video` matches nothing (leading word boundary). When the title is `unmarked` the
    sidecar tier runs: `live_status != "not_live"` (or `was_live`) → `live`, then description
    rules (`Music video by … performing` → official music video; a `Lyrics:` heading line → lyric;
    `Official Audio` or `Listen to … now` → audio), then an exact-match tag table; else
    `unmarked` (findings §1.1, §2.1–2.2, §8.3, §8.18).
56. **The pre-download probe is one cached YouTube oEmbed lookup, and a failure falls back to the
    stored title.** `GET https://www.youtube.com/oembed?format=json&url=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3D<id>`
    with a browser-like User-Agent, `VIBARR_PROBE_TIMEOUT_S` (5 s) and at most one retry
    (`PROBE_ATTEMPTS = 2`), reading `title` (oembed.org/docs, findings §V8-OPEN QUESTIONS 3). Only
    would-be-auto candidates (`result.decision == "auto"`) are probed during discovery; the review
    band is probed only by `classify-content --probe --limit N`; `VIBARR_PROBE_TITLES` (true)
    disables probing. `probed_title` caches a success and `probed_at` records every attempt, so a
    failure (no title) is cached too and never re-probed. A probe failure never fails discovery:
    with no `probed_title` the stored title decides under the same rule — stored
    `official_music_video` stays auto-eligible, anything else or `unmarked` is held. `unmarked`
    after a successful probe stays `pending` (findings §3.1–3.2, §8.12, §8.23).
57. **Per-artist opt-in is limited to the five existing naming tokens; `content_type` keeps its
    naming semantics; the class lives in migration `0004` and `signals_json` version 2.**
    `OPT_IN_KEY` maps `official_lyric → lyrics`, `live → live`, `concert → concert`,
    `interview → interview`, `behind_the_scenes → behind_the_scenes`; an enabled class is not held
    and its row's `content_type` is the matching naming type. Every other class (visualizer, audio,
    cover, remix, instrumental, karaoke, `unmarked`) has no key and stays `music_video`/held. The
    opt-in parse is deliberately stricter than `_content_type_enabled` (an absent key is disabled
    here, enabled there) so the default is held. `0004_content_class.sql` adds nullable
    `content_class`, `content_class_source` (`title|probe|info_json|description`),
    `content_class_evidence` (JSON `{marker, match, field}`), `probed_title`, `probed_at` on
    `video` with no defaults and no other schema change; `signals_json` gains `content_class` and
    `SIGNALS_VERSION = 2`; `content_class` is exposed by `/api/videos`,
    `/api/library/artists/{id}` and the UI (findings §1.2, §1.5–1.7, §2.5, §8.8–8.10, §8.20).
58. **Official-video download jobs get `job.priority` 10, everything else 0, decided inside
    `enqueue_download_jobs`.** `download.download_job_priority(content_class)` returns 10 for
    `official_music_video` and 0 otherwise; `enqueue_download_jobs` applies
    `max(priority, download_job_priority(video.content_class))` per video, so the sweep API, the
    nightly `enqueue_sweep`, the UI check-now form and the CLI sweep all inherit it without edits;
    `retry_video` and `retry_job` apply the same rule. The claim SQL `ORDER BY priority DESC, id
    ASC` is unchanged (`_claimed_download_jobs`), so the hourly budget is spent on official videos
    first (findings §4.1–4.4, §8.5, §8.16).
59. **Post-download reclassification reads the sidecars every download already writes; nothing is
    deleted or moved and there is no OCR, scene or frame analysis.** After placement
    (`download.download_video`, between `_sidecars` and `_clear_staging`) the placed
    `<stem>.info.json` (+ `<stem>.description` fallback) is classified from its real `title`,
    `description`, `tags` and `live_status` (with `was_live: true` mapped to `was_live`); the class,
    source and evidence are written only when they changed and `content_mismatch` (the pre-download
    class differed) or `content_classified` is recorded. `decision`, `status` and files are never
    touched. ffmpeg probes (scene cuts 0–10 at threshold 0.3, unique 1 fps frame hashes 37–90 per
    90 s) did not separate the classes and tesseract/PIL are absent, so OCR of frames stays a
    future option and IMVDb stays off (findings §5.1–5.2, §8.7, §8.14 and the brief's verified
    facts table).
60. **`classify-content` is a maintenance command with no job row: titles with no network,
    `--probe --limit N` for oEmbed, held auto rows cancelled, placed sidecars walked, idempotent,
    one JSON line.** `reclassify.backfill` runs a title pass over every row (writing content
    columns only where the source is NULL/`title`/`probe`, never over a sidecar class), probes at
    most `--limit` rows per run — `probed_at IS NULL`, `status IN ('discovered','queued')`,
    `decision = 'auto'` or NULL, auto rows first then by score — and applies the hold policy only
    to `decision IS NULL`/`'auto'` rows: an `auto` row in `discovered`/`queued` whose class is not
    `official_music_video` becomes `decision = NULL` (held), `status` back to `discovered` when it
    was `queued`, and its `queued` download jobs are cancelled (`state = 'cancelled'`); rows that
    are downloading, placed, failed, ignored, approved or rejected keep their decision. A second
    pass reclassifies placed videos from `<stem>.info.json` (skipping missing ones, `placed_missing`)
    and reports `scanned, updated, unchanged, probed, probe_failed, held, jobs_cancelled,
    placed_checked, placed_updated, placed_missing`. `--probe` ignores `VIBARR_PROBE_TITLES`
    (explicit operator request, the `nfo-refresh`/`VIBARR_WRITE_NFO` precedent) (findings §4.5,
    §5.3, §8.13).

---

## High-finding fixes

61. **A target that belongs to another video is refused, not renamed.** "Belongs" means Vibarr's own rows or
    `file_placed` events say so; the class is `target_conflict` and the job is not retried. Cost: the second
    video stays failed until the operator acts, an unrecorded file is still replaced (needed for crash
    recovery), the reservation is per process, and a stale event can report a conflict after a crash.
62. **Temp files are marked `.vibarr-*.part` and only those are cleaned, after one hour.** `reset_interrupted`
    also skips videos whose download job is running. Cost: orphaned `<name>.part` files from older versions stay
    until removed by hand.
63. **The six-hour tick never re-queues running jobs.** Recovery happens only at startup. Cost: a job left
    `running` by a killed CLI process blocks its refresh until the service restarts.
64. **Every UI POST needs a matching `Origin` (else `Referer`), and `/ui` refuses framing.** `Host` or
    `X-Forwarded-Host` is accepted; the scheme is not compared; no `Referrer-Policy` is sent. The password
    default stays empty with a startup warning. Cost: header-less scripts must use `/api/*`, a proxy that
    rewrites `Host` must send `X-Forwarded-Host`, and DNS rebinding is not covered.
65. **`artist.enabled` is derived on every Lidarr sync; Plex never changes it.** No migration. Cost: a value set
    by hand in SQL is overwritten at the next sync.
66. **Reject and Ignore cancel queued and retry-waiting download jobs, and a claimed job re-checks the video.**
    Retry reuses a waiting job and makes it due now. Cost: a download already running when the video is rejected
    still completes (cancel it on `/ui/jobs`), and a rejected video whose running attempt then fails shows
    `failed` until Retry returns it to `rejected`.

---

## Medium-finding fixes

67. **Only download jobs that name a video count as in flight.** The CLI `sweep` wrapper row has no `video_id`,
    so it takes no slot and no hourly budget. Cost: any future download job without a `video_id` would be
    invisible to the budget.
68. **An archive hit fails the video, and Retry removes its archive entry.** The job ends `done`, so nothing
    retries by itself; the archive is edited in place under yt-dlp's `flock`. Cost: Retry removes the entry
    whatever the failure class was, and a crash during the rewrite can lose trailing entries.
69. **The first bot check pauses the queue until someone resumes it.** The pause and its reason are recorded as
    an audit event, shown on `/ui/jobs`, and `bot_check_detected` is sent; `resume` was added to the CLI. No new
    setting. Cost: one misclassified video stops all downloads, the video that hit the check stays `failed`, and
    downloads already running may fail the same way.
70. **The `httpx` logger is held at WARNING or above.** The notification URL carries a secret topic. Cost:
    request lines disappear for every `httpx` user (Lidarr, Plex and the others), at `DEBUG` too.
74. **A name never matches an artist row that holds a different MBID or Lidarr id.** The lookup order and the
    schema are unchanged, and there is no migration. Cost: an artist whose MBID differs between Plex and Lidarr
    may get a second row, and so may one that returns to Lidarr with a new id when either side has no MBID or the
    MBID changed. Rows merged earlier are not repaired. Two artists with the same name still share one folder in
    the music-videos share, and under `plex-series` both number their episodes from `S01E01`.
75. **Approve, Reject and Relink never take "obtained" away from a placed video.** Approve and Reject keep its
    status; Relink sets `downloaded` in the same update as the track link, before any file moves. No migration.
    Cost: a rejected video whose file is in place stays in the library, as entry 40 intends, and rows that lost
    the state earlier are not repaired. In `symlink` mode Relink still creates no link in the album folder.
76. **A human decision on a video holds for every artist.** A video has one row and one owner, so discovery
    leaves the row alone once a person has approved or rejected it under any artist. No migration. Cost: such a
    video cannot move to another artist, its stored score and titles are no longer refreshed, and decisions
    overwritten earlier are not restored. A video nobody has decided still goes to the artist discovered last.

---

## Low-finding fixes

71. **Tags are embedded in the temp file, before the rename.** The staged file stays untouched, and a failed tag
    write is undone by copying it again. Cost: the optional IMVDb lookup now runs before the file is placed, and a
    failed tag write costs a second copy.
72. **Each request has its own SQLite connection, and multi-step actions run in one transaction.** The connection
    opened at startup stays open for `/api/health` and so that the WAL file is not removed after every request.
    Cost: one connection open per request that uses the database.
73. **Python packages are locked with `uv`, not `pip-tools`.** One `uv.lock` covers the app, the dev tools and the
    image; pip-tools needs several files and cannot hash the Git plugin. The image-only pins of entry 49 moved from
    the Dockerfile to the `image` dependency group, which is not part of the package metadata. `uv` is installed
    with pip in CI and in the build stage and never reaches the runtime image. Cost: `uv lock` must be run after
    every dependency or version change, indirect security fixes arrive only with `uv lock --upgrade`, and the build
    tools (`setuptools`, `wheel`, `hatchling`) and `uv`'s own download are not hash-checked.

---

## Track-match rule (v0.9.0)

77. **Every track Lidarr lists is imported.** `has_file` was added instead of rebuilding `track_ref`, because a
    rebuild would clear every link. Cost: `filename` and `path` are empty strings for fileless tracks, and tracks
    Lidarr no longer lists still count.
78. **The rule: match means title and duration, not the confidence floor.** It runs in discovery, at the download
    claim and after a complete sync. The reason is stored in `error_class` (`no_track_match`). Nothing is rejected
    by a sync or deleted for an artist when the Lidarr fetch failed or was incomplete (a track file without a path,
    no track count, a list shorter than the count), returned no tracks, or the artist is not in Lidarr; a video a
    human approved, rejected or relinked is never touched. These conditions stop rejection and deletion, not the
    return of a rejected video that now matches. In `symlink` mode the link Vibarr created in the album folder is
    removed too, only while it still points at the deleted video. Cost: a deleted file must be downloaded again,
    and an unmatched inline file is only logged.
79. **Approve and relink override the rule.** A relinked video that the rule had rejected returns to the review
    queue instead of downloading at once.

---

## Review and navigation (v0.10.0)

80. **Approve all applies the track-match rule; single Approve still overrides it.** Confirming a count is
    not a judgement about each video, and an approval protects a video from the rule for good. Cost:
    videos of unknown duration must be approved one by one.
81. **The confirmation is tied to the exact set of videos, not to the count.** If that set changes before
    the button is pressed, nothing is approved and the new count is shown. Cost: during a discovery run
    the confirmation may have to be repeated.

---

## Runtime settings (v0.10.0)

82. **The environment wins over the page.** Cost: a variable must be removed before the page can change the
    setting.
83. **Saved values use the existing `setting` table under `config.*`; there is no migration.**
84. **Anything that makes the track rule stricter needs a confirmation tied to the exact list.** This includes
    a lower duration tolerance.
85. **The rule fails towards "off".** An environment `false` is remembered and an unreadable saved value counts
    as off. Cost: the rule may stay off until someone turns it on.

---

## Agent access (v0.10.0)

86. **The official MCP SDK (`mcp==2.4.1`) is a runtime dependency** (owner decision, 2026-12-26). Cost: more
    packages in the image.
87. **`/mcp` is a route behind the REST guard, answers plain JSON and keeps no sessions.** Cost: no progress
    messages and no server-side prompts.
88. **The Host check is off and the Origin check on.** The key already stops DNS rebinding, and a list of
    allowed hosts would need a new setting.
89. **Gated tools use a preview value, not `confirm: true`.** A flag can be set without looking. Cost: two
    calls.
90. **An agent's decision counts as the operator's** (`decided_by = 'user'`); the event names `mcp`.

---

## Review selection and phones (v0.11.0)

91. **Approve selected applies the track-match rule, like Approve all.** A tick in a list is not a judgement
    on the match; the card's own Approve still overrides it. Cost: an unmatched video needs its own Approve.
92. **A selection is confirmed by its ids and covers one page.** A malformed or unknown id refuses the whole
    request, and an empty selection does nothing. Cost: two steps, and a longer queue needs one pass per page.
93. **The review script is inline and optional.** It ships inside the template, so it cannot be missing from
    the image or out of date in a browser cache. Cost: a future Content-Security-Policy needs a hash or nonce
    for it.

---

## Bulk reject (v0.12.0)

94. **Bulk reject ignores the track-match rule.** The rule protects against downloading a wrong video, and a
    reject downloads nothing. Cost: Reject all can take more videos than Approve all for the same filter.
95. **A confirmation is tied to its action as well as its videos.** An approve token cannot confirm a reject, or
    the reverse. Undoing is one video at a time, from Videos.

---

## Delete one video (v0.13.0)

96. **The owner's deletion and the track-match rule share one code path.** The guards and the sidecar list cannot
    drift apart. Cost: videos placed beside a track cannot be deleted here.
97. **A deletion is a human rejection with its own reason (`owner_deleted`).** The reason also protects a video
    that has no candidate row. Only an approval clears it.
98. **A deletion's Plex refresh ignores the debounce.** A skipped scan is never made up, so the entry would stay
    in Plex. Cost: one section scan per deletion.
