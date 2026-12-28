# Troubleshooting

Start with the structured logs (stderr, JSON, one line per event, every line carries a `job_id`) and the audit
table: `/ui/settings`, `/ui/jobs` and `/ui/videos` show what the log says, without `jq`.

```bash
docker logs vibarr --since 1h 2>&1 | grep '"level": "ERROR"'
docker exec vibarr python -m vibarr.cli version
curl -fsS localhost:8484/api/health
```

`/api/health` reports `db` and the resolved `yt-dlp` version; if it says `ytdlp: missing`, every download job
will fail with a clear error.

---

## Startup and configuration

| Symptom | Cause | Fix |
|---|---|---|
| Container exits immediately | invalid `VIBARR_*` value | the error lists every offending variable (`VIBARR_CONCURRENCY: must be 1–4`) |
| `/api/*` answers 503 | `VIBARR_API_KEY` is empty | set it — the image ships without one so `/api/health` still answers for the healthcheck |
| `/api/*` answers 401 | wrong or missing `X-Api-Key` | send the header; `/metrics` needs it too |
| `/ui/*` answers 401 | `VIBARR_UI_PASSWORD` is set | log in as user `vibarr` |
| `/mcp` answers 503 | `VIBARR_API_KEY` is empty | set it and restart |
| `/mcp` answers 401 | wrong key, or the client does not send the header | configure the `X-Api-Key` header ([`mcp.md`](mcp.md)) |
| `/mcp` answers 403 | the request came from a browser page (it has an `Origin` header) | use an MCP client |
| `/mcp` answers 405 | it was opened in a browser; it accepts only POST | use an MCP client |
| UI buttons answer 403 (log event `ui_origin_refused`) | the request's `Origin`/`Referer` does not match the host Vibarr sees | a reverse proxy must pass the original `Host` (including any non-default port) or set `X-Forwarded-Host` |
| Permission denied writing `/music` | the dropped uid cannot write the share | set `VIBARR_PUID`/`VIBARR_PGID` to the owner of the share (Unraid: `99:100`) |
| `no artist source configured` | neither Lidarr nor Plex is configured | set `VIBARR_LIDARR_URL` + `VIBARR_LIDARR_API_KEY` |
| A setting is read-only on `/ui/settings` | its `VIBARR_*` variable is set, and a set variable wins | remove the variable or clear the template field, then restart |
| A saved setting is ignored (log event `saved_setting_ignored`) | the stored value is invalid or unreadable, or the two score thresholds conflict | save the setting again on `/ui/settings`; an unreadable track-match value counts as off |

---

## Import and channels

| Symptom | Cause | Fix |
|---|---|---|
| No artists at all | sync not run yet, or Lidarr unreachable | `docker exec vibarr python -m vibarr.cli sync-artists` and read the JSON line |
| Artist shows `0 found` and `enabled: off` | no track files, and inline mode has nothing to attach to | import the album's tracks in Lidarr first, or switch to `global` mode |
| Artist has no verified channel | no YouTube link in Lidarr, none in MusicBrainz, and search is off or inconclusive | add the channel by hand in `/ui/artists` (override wins over every seed) |
| Candidates never auto-accept for one artist | its best channel is `inferred` (found by search) | approve the channel in `/ui/artists`; until you do, its candidates are forced into review |
| `path_parity` event | Lidarr reports a track path that is not under `VIBARR_MUSIC_DIR` | mount the music share at exactly the path Lidarr uses; the artist's inline placements fail loudly instead of producing wrong names |
| Two artists with the same name are listed | they have different MBIDs or Lidarr ids, so Vibarr keeps them apart | expected; if both are the same artist, compare its MBID in Lidarr and Plex |
| An artist has channels or videos of another artist with the same name | the two were merged before the fix; sync separates only the tracks | check that artist's channels in `/ui/artists` and its videos in `/ui/videos` by hand |

---

## Discovery

| Symptom | Cause | Fix |
|---|---|---|
| `discover` finds nothing | YouTube Music returned nothing for the channel, channel enumeration empty, search off | check `channel_id` on the artist; try `VIBARR_CHANNEL_SEARCH=true` |
| Everything lands in review | the auto-accept band is unreachable with the current weights, or the channel role is weak | the score breakdown in `/ui/review` shows exactly which signals paid out; weights are env-tunable |
| Wrong videos accepted | scoring mis-calibrated for your library | raise `VIBARR_SCORE_AUTO_ACCEPT`, lower `VIBARR_SCORE_KEYWORD_PENALTY` hits, or reject and tune `VIBARR_SCORE_W_*` |
| `ytmusicapi` failures | YouTube Music throttles automated clients | discovery is cached per sweep; re-run later. Channel enumeration and search are independent fallbacks |
| A high-scoring candidate is pending with an `official_lyric` / `official_audio` / `official_visualizer` / `live` / `unmarked` chip instead of auto (log event `candidate_held`) | Owner decision A: only `official_music_video` auto-accepts; anything else that would have auto-accepted is held in review with its class stored | Approve it on `/ui/review` (the row downloads with the default naming). Per-artist class opt-in is not configurable yet |
| Log line `probe_failed` / a row with `probed_at` but no `probed_title` that was held `pending` | the oEmbed title probe failed (timeout, 4xx, network) — discovery never fails on a probe; the stored title decides under the same rule | Nothing to fix: the row is held unless its stored title is an official music video, and a failed probe is cached (`probed_at` set) so it is not retried; approve it in review if it is wanted |
| A video you rejected is back, under another artist | an older version let a second artist's discovery overwrite the decision | click **Reject** again on `/ui/videos`; the decision now holds for every artist |
| A video is rejected with `no_track_match` | no track Lidarr lists for the artist has that title and duration | check the album's monitored release in Lidarr, or approve or relink the video |
| Log shows `track_rule_skipped` | this sync's track list cannot be shown complete: `artist_not_in_lidarr`, `zero_tracks`, `track_files_incomplete` (a track file without a path), `track_count_unknown`, `track_list_short` | nothing is rejected or deleted for that artist by that sync; rejected videos that now match still come back. Fix the cause in Lidarr |

---

## Downloads

| Symptom | Error class | Fix |
|---|---|---|
| Job dead, message says "bot check" | `bot_check` | set `VIBARR_POT_PROVIDER_URL` to a bgutil provider first, then mount cookies (§2 of operations) or pin `VIBARR_YTDLP_PLAYER_CLIENT` (`auto` already tried the embedded client once). The queue is paused: resume it (**/ui/jobs → Resume** or `python -m vibarr.cli resume`), then **Retry** |
| Video failed, message says "the download archive already lists this video" | yt-dlp's archive has the id but Vibarr has no file for it | **Retry** on `/ui/problems` removes the archive entry and downloads it again |
| Job dead, message says "already belongs to video" | `target_conflict` | two videos want the same file name; nothing was overwritten. **Ignore** this one, or remove or relink the other, then **Retry** |
| Job failed repeatedly | `geo_blocked` | the upload is not available in your region |
| Job failed | `members_only` | needs a members cookie; otherwise give up on that video |
| Job failed | `removed` | the video is gone; reject it |
| Job failed | `age_gated` | cookies from a signed-in session |
| Job failed | `no_stream` | no H.264/AAC stream to fetch; Vibarr does not transcode |
| Job failed with `n challenge solving failed` or "Only images are available" in the log | `no_stream` | yt-dlp's YouTube `n` challenge needs the EJS solver scripts; the current image (v0.6.1+) bundles `yt-dlp-ejs` 0.9.0 — run the current image and **Retry** the video. If yt-dlp was installed outside the image by `python -m vibarr.cli upgrade-ytdlp`, that tools venv has no solver: `docker exec vibarr /config/tools/bin/pip install yt-dlp-ejs==0.9.0` (version must match what that yt-dlp expects) or go back to the image's bundled yt-dlp |
| Downloads slow down while jobs stay queued; log shows `download_budget_spent` | the rolling hourly cap counts completed downloads in the past hour plus download jobs in flight and pauses claiming until the window frees | expected: queued jobs resume automatically; raise `VIBARR_MAX_DOWNLOADS_PER_HOUR` if you want more |
| Downloads stop during the night | `VIBARR_QUIET_HOURS` window | expected |
| Second sweep re-downloads something | the placed file is gone or was moved by hand | restore it, or reset the row's `path`; the yt-dlp archive still prevents a re-download when the staging entry is intact |
| Files named `.vibarr-*.part` appear | a crash mid-placement | a start more than one hour later removes them; `*.part` files left by 0.8.0 or older are not removed automatically — check them and delete by hand |
| A download failed with `FileNotFoundError` on `tvshow.nfo.part` (v0.7.0) | two concurrent downloads of the same artist shared one `.part` temp name | upgrade to v0.7.1 (every write now uses a unique `*.part` temp); **Retry** the video on `/ui/problems` |
| Log shows `show_sidecar_failed` | a show-level sidecar (`tvshow.nfo`, `poster.jpg`, `fanart.jpg`, `Season 01/Season01.jpg`) could not be written; the video and episode NFO are already placed | nothing urgent: the next download for that artist or `python -m vibarr.cli nfo-refresh` rewrites it |
| Event `content_mismatch` for a downloaded video | the placed file's `.info.json` (title, description, tags, live status) classified differently from the pre-download class | Nothing is deleted or moved; the row's `content_class` and `content_class_source` show the sidecar verdict — inspect it on `/ui/videos`; `python -m vibarr.cli classify-content` re-applies the same classification to every placed video |

A dead job keeps its `error` and `attempts`. `Retry` grants exactly one more attempt; if it fails again the job is
dead again — that is deliberate, so a permanently broken video cannot loop.

---

## Files and naming

| Symptom | Cause | Fix |
|---|---|---|
| Two filenames differ from what you expected | the inline name keeps the type token while the share name has none (`Artist - Title-video.mp4` inline vs `Artist - Title.mp4` in the share); the track may also be `unlinked` and using the global name | relink it in `/ui/videos`; the file moves under the atomic rule and both paths are logged |
| Name is truncated | 200-character cap: only the descriptive part is cut, the track prefix (and, inline, the type token) are never cut | nothing to fix |
| Non-ASCII characters mangled | `sanitise()` strips only the seven Windows-reserved characters (`/ : * ? " < >` and the pipe) and collapses whitespace; the rest is preserved | check the filesystem encoding of the share |
| A video is nested under the wrong album | the matched track belongs to a different album | relink to the right track |
| Episode numbers are out of date order | numbers are persisted at first placement (migration `0003` numbers existing videos by publish date, `video_id` tie-break) and never renumbered; a new video appends the next number | by design — nothing to fix |
| Episode numbers have a gap | a placement that was assigned a number and then failed/collided keeps it | expected; Plex tolerates gaps |
| `nfo-refresh` says `VIBARR_NFO_PROFILE=plex-series needs the Season 01 layout` | the share is still flat (v0.6.x layout) | run `python -m vibarr.cli upgrade-share` first |
| Artist renamed and the show folder name did not change | the show folder name comes from the artist name at placement time | re-run `upgrade-share` to move/rename into the new show folder (numbers stay with the videos) |
| A video's file is in place, but the library does not show it as obtained | an older version lost the state on Approve, Reject or Relink | click **Approve** on `/ui/videos` if it is not approved yet, then run **Check now** on `/ui/jobs`: the existing file is found and nothing is downloaded again. The artist must be enabled and below its `max_videos` limit, the video's content type must be enabled for the artist, and for a tracks-only artist the video must be linked to a track |
| Relink in `symlink` mode created no link in the album folder | links are only created when a video is downloaded | `symlink` mode is unsupported (use `inline` or `global`); known limit: the file in the share and the track link in Vibarr are correct |
| A downloaded video disappeared after upgrading | the track-match rule (v0.9.0) deleted it: it matches no track Lidarr lists (event `track_rule_deleted` names the artist, title and path) | click **Approve** on `/ui/videos` to download it again, or set `VIBARR_REQUIRE_TRACK_MATCH=false` and run `discover` |
| Log shows `track_rule_kept` | an unmatched video was not deleted: `outside_share` (placed beside a track), `not_a_vibarr_video`, `share_unavailable`, `path_shared` (another video has the same path) | nothing is changed; remove the file by hand if you do not want it, or restore the share |
| A video you deleted is still listed in Plex | `VIBARR_PLEX_VIDEO_SECTION_ID` is not set, or Plex does not empty its trash after a scan | set the section id; in Plex turn on **Empty trash automatically after every scan**, or empty the trash of that library by hand |

The dry-run page (`/ui/dryrun`) prints the exact filename and absolute path for every pending video in every
mode. If a sweep would do something surprising, look there first — it cannot disagree with the writer, because
both call the same function.

---

## Plex

| Symptom | Cause | Fix |
|---|---|---|
| Banner on `/ui/settings` says Plex refresh is failing | the scan or the item refresh raised | check `VIBARR_PLEX_URL`/`VIBARR_PLEX_TOKEN`, then **Settings → Refresh Plex now** |
| Nothing refreshed at all | `VIBARR_PLEX_REFRESH=never` or URL/token missing | set them; `auto` is the default |
| Refresh runs but the video does not appear | often metadata caching: Plex has not rescanned that artist yet | wait for the debounce (10 min), or refresh the artist's metadata in Plex by hand |
| Videos do not appear in global mode | Plex's *Global music video path* is unset | set it in Plex → Settings → Server → Extras (and if files from v0.5.0 still end in `-video`, run `python -m vibarr.cli rename-share`) |
| Inline video ignored | file is not beside a track of that artist, or the prefix is not the exact track stem | check the filename against the track's; relink if the track changed (in the unsupported `symlink` mode Relink creates no link) |
| `artist_not_in_plex` in the refresh event | the artist is not in the Plex library yet | add/scan the artist in Plex; Vibarr cannot refresh an artist Plex does not know |
| `no_artist_directory` in the refresh event | no path Vibarr could name for the partial scan | falls back to one library-wide scan per hour — expected in a pure global-mode layout |
| Music Videos library shows no metadata | the library's agent is not Plex NFO Movie, or the sidecars were written with the `kodi` profile | for files created before v0.6.0 run `python -m vibarr.cli rename-share` first, then `python -m vibarr.cli nfo-refresh` (with `VIBARR_NFO_PROFILE=plex`), then select **Plex NFO Movie** for the library in Plex (Advanced → Agent) and refresh the section (`docs/plex-integration.md` §5) |
| Artist shows as a show but no episodes / a `Season 01` folder is empty | no episode file with an `sXXeYY` token in the season folder, or the library points at the wrong folder depth | run `upgrade-share`, point the library at the folder holding the artist folders, rescan (`docs/plex-integration.md` §6) |
| Nothing from the share appears in a TV Shows library | the library's Agent is not **Plex NFO Series**, or the section still points at flat `Artist - Song.mp4` files | select the agent, run `upgrade-share`, delete any old Movies-type section on the same path |
| Episodes appear but no show poster / episode thumb | local art needs a Library Scan (not only Refresh Metadata) | check *Use local Assets* if present; the files are `poster.jpg`, `fanart.jpg`, `Season 01/Season01.jpg`, `<episode stem>.jpg` |
| An artist shows a song name only / flat list | the old Music Videos library is still pointed at the share (delete it), or the video is inline-placed (`plex-series` only affects share placements) | delete the old library, confirm the share layout, or keep inline videos in the music library |

Plex's own client evidence (the video present with the right title, and direct play) has to be checked in Plex or
on a client; the API cannot prove playback. `docs/plex-integration.md` §4 has the checks.

---

## Notifications and metrics

| Symptom | Cause | Fix |
|---|---|---|
| No notifications | `VIBARR_NOTIFY_URL` empty | set it; notifications are off by default |
| Notification arrives but repeats daily | by design: `artist_first_failure` re-notifies after 24 h if the class is unchanged | fix the underlying failure |
| `/metrics` 401/503 | missing/empty `VIBARR_API_KEY` | same rule as `/api/*` |
| Counters look stale | the exposition is a live read of the database; a value only moves when the row moves | check `/api/stats` for the same numbers |

---

## When in doubt

1. `/ui/library` — start here (the bare `/` and `/ui` redirect to it). When `VIBARR_UI_PASSWORD` is set, log in with HTTP Basic user `vibarr` and that password.
2. `curl -fsS localhost:8484/api/health` — service, database, yt-dlp.
3. `/ui/settings` — queue state, next sweep, Plex health, disk threshold.
4. `/ui/jobs` — every download job with its attempts and last error.
5. The `event` table is the audit trail: every placement, removal, relink, rejected candidate and Plex refresh
   with its inputs. `docker logs` shows the same information with `job_id`.
