# Plex integration

How Vibarr makes Plex show an artist's music videos, and what to check when it does not.

Everything here is Plex's own documented behaviour: two placement schemes, six filename tokens, and the rule
that a **refresh** — not just a scan — is what attaches a new local video to an existing artist.

---

## 1. The two placements

Plex accepts music videos in exactly two places (Plex support: *Adding local artist and music videos*).

### Inline — beside the track (default)

```
Music/<Artist>/<Album>/<Track filename> - <Descriptive name>-<Type>.mp4
```

> "must start with the exact filename of the corresponding music track and must be in the same directory as
> that track"

That is why Vibarr never re-derives a filename from a rename template: it reuses the exact basename Lidarr
reported for the matched track. If Lidarr sees `Artist - Album - 01 - Title.flac`, the video is

```
Artist - Album - 01 - Title - Title-video.mp4
```

The track prefix is never truncated, even at the 200-character cap — only the descriptive part is.

There is also a second inline shape for videos that belong to the artist but not to a specific track
(`<Artist>/<Album>/<Descriptive>-<Type>.mp4`), which Vibarr does not use by default: an unmatched video is
rejected (`VIBARR_REQUIRE_TRACK_MATCH`, on by default). With the setting off it is placed in the global layout and
marked `unlinked` instead, and only moves inline after you relink it to a track.

### Global — a music-video folder

```
<GlobalFolder>/<Artist>/<Artist> - <Descriptive name>.mp4
```

A trailing Plex music-video type token in a Movies-type library (Plex NFO Movie) is treated as a local-extra
suffix, so the file is attached as an extra (or not indexed at all) instead of becoming a library item — share
files omit **every** type token. Inline names keep theirs; the symlink's stored file follows the global shape
while the link in the album folder keeps the inline name. Evidence (`findings §V4-1.1–§V4-1.3`): Plex's *Adding
Local Artist and Music Videos* lists the six music-video type tokens, defaults an omitted token to `-video`, and
its own global-folder examples are tokenless; Plex forum reports (S8/S9) plus the live tests against Plex Media
Server 1.43.6 show the trailing token being parsed as an extra suffix; Plex's *Local Files for Movie Trailers and
Extras* lists eight movie-extra suffixes (`-behindthescenes`, `-deleted`, `-featurette`, `-interview`, `-scene`,
`-short`, `-trailer`, `-other`) and does **not** name `-video` (`findings §V4-1.2`).

Plex's global music-video folder is a **server-wide** setting: *Settings → Server → Extras → "Global music video
path"*, not a per-library one. Point it at the container's `/musicvideos` share (as Plex sees it) and set
`VIBARR_OUTPUT_MODE=global`.

Under `VIBARR_NFO_PROFILE=plex-series` the share filename is `Season 01/<Artist> - S01E01 - <Song>.mp4` instead
of `<Artist>/<Artist> - <Song>.mp4`, and only a **TV Shows**-type library (not Plex's global music-video folder)
indexes it, because a TV library needs the `sXXeYY` token (`findings §V6-2.1`, `§V6-5.4`; see §6).

Use global mode when the music share is read-only for the Vibarr user, or when you keep videos off the music
disks entirely.

### Symlink (unsupported)

**`symlink` mode is unsupported — use `inline` or `global`.** The setting is still accepted: it stores the file once
(global layout) and places a symlink with the inline name beside the track when the video is downloaded. Relink,
`rename-share` and `upgrade-share` do not create or repoint those links, and Plex's handling of symlinked media
depends on the server configuration and has **not been verified on every platform**. When the track-match rule
deletes a video, it also removes the link Vibarr created for it in the album folder, if that link still points at
the deleted file.

---

## 2. Content-type tokens

The token is written explicitly on every **inline** file. Omitting it makes Plex default to `-video`, but Vibarr
never relies on that. Share files carry **no** token of any content type — the type lives in the NFO `<genre>` /
`<originaltitle>` and the embedded tags only — and never use `-video` or any Plex Movies local-extra suffix
(`-trailer`, `-featurette`, `-interview`, `-behindthescenes`, `-scene`, `-short`, `-deleted`, `-other`;
`findings §V4-1.2`).

| Vibarr `content_type` | Inline filename token | Default per artist |
|---|---|---|
| `music_video` | `-video` | on |
| `live` | `-live` | off |
| `lyrics` | `-lyrics` | off |
| `concert` | `-concert` | off |
| `interview` | `-interview` | off |
| `behind_the_scenes` | `-behindthescenes` | off |

Per-artist switches live in `artist.content_types` (JSON) and are not configurable yet: no UI control or API
route sets them. Detection comes from the upload title
(`interview`, `behind the scenes`/`bts`, `concert`/`live at`, `lyric`) and only affects naming — the scoring
penalties are independent and always apply.

The six tokens map one-to-one onto Plex's extras subtypes: `musicVideo`, `liveMusicVideo`, `lyricMusicVideo`,
`concert`, `interview`, `behindTheScenes`.

---

## 3. Refresh: why a scan alone is not enough

Plex's own documentation says it: after adding local video files you must **refresh the corresponding artist**
so the new videos are picked up. A library scan indexes the files, but the association with the artist is
metadata work.

Vibarr therefore does two calls per completed batch, in this order:

| Step | Call | Purpose |
|---|---|---|
| 1 | `GET /library/sections/{id}/refresh?path=<artist directory>` | partial scan of that artist's directory (Plex ≥ 1.20.0.3125) |
| 2 | `PUT /library/metadata/{ratingKey}/refresh` | item metadata refresh — the step that attaches the videos |

> **Method matters on step 2.** The refresh is a `PUT`. A `GET` to the same path answers `404` on current
> Plex servers (probed against a live server while building this release); `PUT` answers `200`. Vibarr sends
> the `PUT`.

The `ratingKey` comes from `GET /library/sections/{id}/all?type=8` (type `8` = artist), matched by MusicBrainz
id first and by name second. That listing is cached for an hour; the per-artist calls are debounced to one pass
per 10 minutes. Both windows are configuration:

- `VIBARR_PLEX_REFRESH_ARTIST_DEBOUNCE_S` (default `600`)
- `VIBARR_PLEX_REFRESH_LIBRARY_DEBOUNCE_S` (default `3600`)

Deleting a video through Vibarr queues the same refresh, and it does not wait for these windows. Plex removes
the entry only if **Empty trash automatically after every scan** is on (Settings → Library), and the Music Videos
library is scanned only when `VIBARR_PLEX_VIDEO_SECTION_ID` is set.

If an artist has no directory in the music share that Vibarr can name — global mode, or a path-parity failure —
one library-wide scan is used instead, still limited to one per hour.

### What "refresh" costs

A partial scan of one artist directory is cheap; a library-wide scan walks the whole music library. Vibarr only
issues the library-wide scan when it has no per-artist path, and never more than once an hour, so a five-artist
batch is five small scans plus five metadata refreshes.

### Failures

Both calls are attempted; a failure is recorded as an `event kind='plex_refresh'` row with the artist, path,
`ratingKey` and error class, and shows up as a banner on `/ui/settings`. A failed refresh never fails a
download batch — the files are already correct on disk, and **Settings → Refresh Plex now**
(`POST /api/plex/refresh`) retries when Plex is reachable again.

The token is sent as the `X-Plex-Token` header, never in a URL, so it cannot leak through request logging.

---

## 4. Verifying it worked

1. `ls` the artist directory — the video file is there with the type-token suffix inline, without it in the share
   (with `plex-series`, `Season 01/<Artist> - S01E01 - <Song>.mp4`).
2. In Plex, open the artist: the video appears under the album it belongs to (inline) or under the artist's
   videos (global), with the song title as its title, the album name and the album year.
3. Play it on a client. Direct play means no transcoding: H.264 video, AAC audio, MP4 container, `moov` before
   `mdat`. Check the file directly:

```bash
ffprobe -v error -select_streams v:0 -show_entries stream=codec_name -of default=nw=1:nk=1 file.mp4   # h264
ffprobe -v error -select_streams a:0 -show_entries stream=codec_name -of default=nw=1:nk=1 file.mp4   # aac
ffprobe -v error -show_entries format=format_name -of csv=p=0 file.mp4                                # mov,mp4,m4a,...
python scripts/check_faststart.py file.mp4                                                            # moov-first: yes
```

4. Force a refresh by hand if you changed something outside Vibarr: `POST /api/plex/refresh` with your API key,
   or Plex → artist → ⋯ → Refresh Metadata.

### If the video does not appear

- **Wrong title or no album.** The NFO is beside the file (`<stem>.nfo`); check it carries title/album/year.
  Plex prefers embedded tags and the NFO for local assets — if your server is set to "prefer local metadata"
  vs "Plex Music" the result can differ. For a Movies-type **Music Videos** library read by Plex's **Plex NFO
  Movie** agent, see §5 below.
- **Video shows as a separate "movie".** The token is missing or the file is not inside the music library tree
  Plex scans. Inline mode requires the file to sit in a directory that already contains a track by that artist.
- **Inline video ignored.** The prefix must be the *exact* track filename stem. If Lidarr renamed tracks after
  the video was placed, relink or re-place the video (`inline` mode; in the unsupported `symlink` mode Relink
  creates no link).
- **Global mode, nothing at all.** Plex's global music video path is unset — that setting must point at the
  music-video share before the folder is scanned at all.

---

## 5. Plex metadata for the Music Videos library (Plex NFO Movie)

A Movies-type library pointed at the music-videos share — the **Music Videos** library — can take its metadata
from Plex's first-party **Plex NFO Movie** agent (`tv.plex.agents.nfo.movie`). Vibarr writes the sidecars it
reads; no plugin, custom agent or scanner bundle is involved, and Vibarr never writes to Plex beyond the two
refresh calls in §3 plus the optional section scan below.

For a **TV-Shows-type** library with Plex's **Plex NFO Series** agent — artist = show, video = episode — see §6.

### The sidecar set

With `VIBARR_NFO_PROFILE=plex`, every obtained video stored under `VIBARR_MUSICVIDEOS_DIR` (global and symlink
placements) gets three files beside it:

| File | What it is |
|---|---|
| `<video stem>.nfo` | a Kodi-valid `<movie>` document (the exact-filename form Plex documents: *match the exact filename of the movie file*) |
| `<video stem>.jpg` | the poster — Plex's documented shared-folder per-file name |
| `<video stem>-fanart.jpg` | the background — the same image |

`<thumb>` and `<fanart>` inside an NFO are read by Plex as **URLs only**; local images are picked up through
Plex's own local-asset naming (`findings §2.4`), which is why the artwork files above use the stem-keyed names
from Plex's *Local Media Assets – Movies* article (`findings §2.2`). The stems are the tokenless share name
(`Artist - Title`), so `<stem>.nfo`, `<stem>.jpg` and `<stem>-fanart.jpg` follow `Artist - Title.mp4`. The `kodi`
profile (the default) is unchanged: `<stem>.nfo` with a `<musicvideo>` root, `<stem>-thumb.jpg`, and — only in
Vibarr-owned global artist folders — `poster.jpg` / `fanart.jpg`. Inline-placed files always keep the `kodi`
profile.

**Nothing is ever deleted** by either profile or by the backfill. A folder-level `poster.jpg`/`fanart.jpg`
written by an earlier release stays where it is (see Limitations).

### The mapping

Built by the same metadata assembler as the Kodi `<musicvideo>` NFO (`download.assemble_metadata`), so both
profiles agree on every field. Empty values are omitted rather than written blank; every text node is XML-escaped.

| `<movie>` element | Source |
|---|---|
| `<title>` | the song title (falling back to the raw upload title) |
| `<originaltitle>` | the raw upload title |
| `<plot>` | the cleaned upload summary (URLs, hashtags and credit lines stripped) |
| `<premiered>` | the release date, `YYYY-MM-DD` |
| `<year>` | the release year |
| `<genre>` | the content-type genre (e.g. `Live`) plus `Music Video`; just `Music Video` for a music video |
| `<studio>` | the album label, when known |
| `<director>` | the IMVDb director, when known |
| `<set><name>` | the artist name — reads as a Plex **collection** |
| `<uniqueid type="vibarr" default="true">` | the YouTube video id (the only uniqueid) |

No second `<uniqueid>`, no `<thumb>`/`<fanart>`, no provenance tags in this profile. The research found no
Plex-recognised identifier type for YouTube ids, so `type="vibarr"` is the documented `type`+value rule Plex
uses to build its GUID (`tv.plex.agents.nfo.movie://movie/vibarr_<video_id>`; `findings §1.4`).

### The owner's manual step

1. In Plex: the **Music Videos** library → **Manage → Advanced → Agent → Plex NFO Movie**
   (`tv.plex.agents.nfo.movie`). Requires Plex Media Server **1.43.1** or newer.
2. Refresh the section once — **Settings → Refresh Plex now** (`POST /api/plex/refresh`), Plex's own refresh,
   or the given `VIBARR_PLEX_VIDEO_SECTION_ID` (below).
3. To rewrite files already on disk, run the backfill once (see below). Re-downloading is never needed.

### Optional section refresh

`VIBARR_PLEX_VIDEO_SECTION_ID` (default `0` = off) names the Music Videos section. When set — and
`VIBARR_PLEX_REFRESH=auto` with the Plex URL and token present — the existing post-batch flow also issues one
**section-level** `refresh` for that section (no `path`), debounced with the same hourly library window as the
other library-wide Plex work. Failures are recorded as normal `plex_refresh` events (artist `video_section`) so
the existing `/ui/settings` banner and metrics cover them unchanged. `GET /api/plex/status` reports
`video_section_id` and `video_section_enabled`.

### The backfill command

```bash
docker exec vibarr python -m vibarr.cli nfo-refresh
```

Reads the obtained videos from the database, rewrites NFO + artwork for the ones whose recorded path is inside
`VIBARR_MUSICVIDEOS_DIR` with the configured profile, and prints one JSON summary line:

```json
{"checked": 42, "written": 42, "unchanged": 0, "missing": 0, "skipped_outside": 0}
```

- **Idempotent:** files whose bytes already match are not rewritten, so a second run reports `written: 0`.
- **Contained:** a path outside `VIBARR_MUSICVIDEOS_DIR` is refused before any read or write and counted as
  `skipped_outside`; a recorded file that is no longer on disk is counted as `missing` and skipped.
- **Hands off:** never re-downloads, never touches the video or audio files, makes no IMVDb lookup (so a
  backfilled NFO has no `<director>` unless the file was downloaded with IMVDb enabled), and needs no network.
- **`VIBARR_WRITE_NFO=false`** only skips sidecars at download time; `nfo-refresh` writes them anyway — it is an
  explicit operator request. No job row is created (like `migrate` and `upgrade-ytdlp`).
- On `VIBARR_NFO_PROFILE=plex-series`, `nfo-refresh` writes the series sidecar set (`tvshow.nfo`, the episode
  `<episodedetails>` NFO and art, show/season art) and refuses a share that is still flat (run `upgrade-share`
  first — §6.6).

### Upgrading share files written before v0.6.0: `rename-share`

v0.5.0 and earlier named share files `Artist - Song-video.mp4`; the tokenless share name is `Artist - Song.mp4`.
`rename-share` renames the existing obtained files under `VIBARR_MUSICVIDEOS_DIR` whose stem ends in a Plex
music-video type token (`-video`, `-live`, `-lyrics`, `-concert`, `-interview`, `-behindthescenes`, matched
case-sensitively) to the tokenless name, renames every same-stem sidecar (`.nfo`, `.jpg`, `-fanart.jpg`,
`-thumb.jpg`, `.description`, `.info.json`) and updates `video.path`. It prints the same shape of JSON summary as
`nfo-refresh`, with its own keys:

```bash
docker exec vibarr python -m vibarr.cli rename-share
# {"checked": 2, "renamed": 2, "unchanged": 0, "missing": 0, "outside": 0, "conflicts": 0}
```

Run it **before** `nfo-refresh` on an upgraded library. It never touches media content, refuses paths outside
`VIBARR_MUSICVIDEOS_DIR` (counted `outside`), reports a target-name collision as `conflicts` and never overwrites
(file, sidecars and row left untouched), leaves a missing video's sidecars alone (`missing`), counts already-plain
names `unchanged`, is idempotent (`renamed: 0` on a second run), runs without a job row and makes no network call.

### Limitations

- **`<year>` is written, but Plex's documented movie tag list names only `<premiered>`** (`findings §1.3`); the
  date is always written when known, which is what Plex reads.
- **The artist is a collection, not part of the title.** `<set><name>` appears as a Plex collection only when the
  library's automatic-collection setting allows it (*Advanced → Minimum automatic collection size* must be set;
  `findings §1.5`). That is a Plex-side setting and Vibarr does not change it.
- **Only global/symlink-layout videos get the `<movie>` profile.** Inline videos keep the Kodi `<musicvideo>` NFO
  and stay Music-library extras (owner decision 2B); the Music Videos library covers `VIBARR_MUSICVIDEOS_DIR`.
- **Plex has no music-video NFO support.** `tv.plex.agents.nfo.music` covers artist and album NFO only (from
  1.43.5) and no source documents a `<musicvideo>` NFO (`findings §3`). Vibarr does not depend on it.
- **`uniqueid type="vibarr"` is unverified live.** Plex builds its GUID from `type`+value and documents no
  whitelist, but no public example shows a custom type matching an item. If Plex leaves items unmatched, that is
  the first thing to check with the owner (`findings §1.4`, §6 OQ3).
- **A folder-level `poster.jpg` / `fanart.jpg` from an earlier release** is not a per-video selector in a shared
  artist folder (`findings §2.3/§2.5`). Delete it by hand if Plex shows one poster for every item.
- **The local-assets switch may matter.** Plex documents *Use local Assets* for the Plex Movie agent; whether
  the built-in NFO agent needs it is not stated (`findings §2.4`, §6 OQ6). If posters do not appear, check that
  setting first.
- **The poster is the 16:9 upload thumbnail** named `<stem>.jpg`; Plex may crop it.
- **Share filenames carry no type token; a literal song title ending in one is kept as typed.** `sanitise` is
  unchanged and preserves `-`, so a title that literally ends in `-video` (or another type token) produces a share
  name ending in it; `rename-share` treats a file whose name already equals the canonical share name as
  `unchanged`.
- **`rename-share` renames only files inside `VIBARR_MUSICVIDEOS_DIR`.** It does not repoint symlink-mode
  (unsupported) links in album folders, and Relink does not either — fix or remove those by hand. The rename is
  one-way: there is no reverse command.
- **Nothing is deleted.** Files written by earlier releases stay in place; `nfo-refresh` never removes anything.

---

## 6. Plex series layout: artist = show, music video = episode (Plex NFO Series)

`VIBARR_NFO_PROFILE=plex-series` writes the music-videos share as a **TV Shows**-type Plex library: with Plex's
first-party **Plex NFO Series** agent (`tv.plex.agents.nfo.series`) **each artist is a show** and **each music
video is an episode of `Season 01`** (`findings §V6-0`, `§V6-1.1`). No plugin, custom agent or scanner bundle
is involved (P1 documents the agent for TV Shows libraries; Plex Media Server **1.43.1 or newer** is required —
`findings §V6-0`). `kodi` (the default) and the `plex` movie profile of §5 are unchanged; inline placement is
byte-for-byte unchanged and never gets an episode number. The old `plex` movie layout and §5 remain for rollback.

### 6.1 The tree

```
/media/MusicVideos                      ← the TV Shows library's folder (holds the show folders)
  /Adele                                ← show folder = sanitised artist name; tvshow.nfo <title> = artist name
    tvshow.nfo                          ← <tvshow> (title, plot, premiered, genre, uniqueid)
    poster.jpg                          ← show poster  (P3: folder|poster|show)
    fanart.jpg                          ← show background (P3: art|backdrop|background|fanart)
    /Season 01                          ← English word "Season" + two digits (P2)
      Season01.jpg                      ← season poster (P3: SeasonXX.ext inside the season folder)
      Adele - S01E01 - Chasing Pavements.mp4   ← episode (<ShowName> – sXXeYY – Optional_Info.ext, P2)
      Adele - S01E01 - Chasing Pavements.nfo   ← <episodedetails> (same stem as the episode, P1)
      Adele - S01E01 - Chasing Pavements.jpg   ← episode thumb (P3: identical name beside the episode)
```

Notes: the show folder keeps today's sanitised name (`naming.sanitise(artist) or "Unknown"`); the filename prefix
is the sanitised artist, and the `S01E01` token is the part Plex requires (`<ShowName> – sXXeYY – Optional_Info.ext`,
P2; `findings §V6-2.1`); the 200-character cap cuts only the song part, never the `Artist - S01E01` prefix. There
is **no** `-fanart.jpg`, `-thumb.jpg` or `season.nfo` (`season.nfo` is "mostly ignored and not required" per P1;
the TV docs have no `-thumb.jpg`/`-fanart.jpg` at episode level — `findings §V6-4`). An artist with zero episode
files shows nothing in Plex (F12, `findings §V6-5.4`), so `Season 01` is created only when an episode lands in it.

### 6.2 Mapping — `<tvshow>` (`tvshow.nfo`, one per show folder)

Tags from P1's documented `<tvshow>` table (`findings §V6-1.3`):

| Element | Value |
|---|---|
| `<title>` | the artist name |
| `<plot>` | the artist overview, cleaned (omitted when empty) |
| `<premiered>` | the earliest publish date of the artist's placed videos, `YYYY-MM-DD` (omitted when unknown) |
| `<genre>` | `Music Video` plus the content-type genres of the artist's placed videos, one tag each |
| `<uniqueid type="musicbrainz" default="true">` | the artist's MusicBrainz id when known |
| `<uniqueid type="vibarr" default="true">` | otherwise `vibarr-artist-<artist_id>` |

Exactly one `<uniqueid>` is written (Plex builds the GUID from `type`+value; a missing uniqueid risks an
unmatched item that Plex will not load — `findings §V6-6`, F10). No `<thumb>`/`<fanart>` elements: Plex reads NFO
images as URLs only; local images come from the documented filenames (`findings §V6-1.3`).

### 6.3 Mapping — `<episodedetails>` (`<episode stem>.nfo`)

| Element | Value |
|---|---|
| `<title>` | the song title (fallback: the raw upload title) |
| `<showtitle>` | the artist |
| `<season>` | `1` |
| `<episode>` | the persisted episode number — identical to the `S01E<nn>` in the filename (`findings §V6-3`) |
| `<plot>` | the cleaned upload summary |
| `<aired>`, `<premiered>` | the release date, `YYYY-MM-DD` |
| `<director>` | the IMVDb director when known |
| `<uniqueid type="vibarr" default="true">` | the YouTube video id |

Empty elements are omitted; every text node is XML-escaped. P1's documented episode table lists only `title`,
`season`, `episode`, `plot`, `aired`, `director`, `credits`, `actor`; `<showtitle>`, `<uniqueid>` and
`<premiered>` are **not** in it, but Plex staff said tags may have been left out "for brevity" and community NFOs
carry them (`findings §V6-1.4`, `§V6-6`).

### 6.4 Artwork

From `findings §V6-4` (P3): show poster `poster.jpg`, show background `fanart.jpg`, season poster
`Season 01/Season01.jpg`, episode art `<episode stem>.jpg` — all copied from the video's upload thumbnail. Show
and season images are written **only when absent** (an existing image is never replaced — including a `kodi`
folder-level `poster.jpg`/`fanart.jpg`); episode art and NFOs are rewritten only when their bytes change;
formats `jpg|jpeg|png|tbn`. No `-thumb.jpg`, no `<stem>-fanart.jpg`, no `Season 01/poster.jpg` (P3 requires the
season poster name `SeasonXX.ext`).

### 6.5 Episode numbering

Season 01 only; one number per artist, persisted in `video.episode_number` (migration `0003`). Existing placed
videos were numbered by the migration in deterministic order (publish date ascending, undated last, tie-break
`video_id`); a newly placed video appends the next free number; an assigned number is never changed —
re-downloading, `nfo-refresh`, `upgrade-share` and an artist rename all keep it (the number belongs to the video
row); two artists each start at 1; numbers can have gaps (e.g. after a reported collision), which Plex tolerates
(`findings §V6-3`); the season is always 1, there are no Specials.

### 6.6 Owner runbook — setting up the Plex library

**The team never touches Plex; these are the owner's steps.**

1. Deploy Vibarr 0.7.0 and set `VIBARR_NFO_PROFILE=plex-series` in the container environment (Unraid: template →
   *NFO profile*). The migration `0003` runs at start-up.
2. Migrate an existing share: `docker exec vibarr python -m vibarr.cli upgrade-share` (see below). For a
   brand-new share with no files, skip. Optionally `docker exec vibarr python -m vibarr.cli nfo-refresh`
   afterwards (idempotent).
3. **Delete the old Movies-type Music Videos library (section 11) once the new library works.** Plex cannot
   change a library's type — *"When editing a Library, you can change every setting except the type (Movie, TV
   Show, etc.)"* (P4; `findings §V6-5.1`) — and P2 warns that mixing movie and TV content under one path "will
   likely result in incorrect matching … some files being completely ignored". The old library is **replaced,
   not converted**; do not leave both libraries pointed at `/media/MusicVideos`.
4. In Plex Web: **Settings → Manage → Libraries → Add Library**, choose **TV Shows** as the library type
   (`findings §V6-5.2` step 2; P1 step 3).
5. Point the library at **`/media/MusicVideos`** — the folder that contains the `<Artist>` folders, not an
   artist folder itself (P2 "Tip!"; `findings §V6-5.2` step 3). The container path is `/musicvideos`
   (`VIBARR_MUSICVIDEOS_DIR`).
6. Before saving, open the **Advanced** pane and set **Agent → `Plex NFO Series`**
   (`tv.plex.agents.nfo.series`; P1 step 5). **Scanner:** leave the TV Shows default — Plex's NFO article names
   no scanner to change; a TV Shows library created with this agent reports `agent: tv.plex.agents.nfo.series`,
   `type: show` and (third-party fixture) `scanner: Plex TV Series` (`findings §V6-5.2` step 4). If
   `Plex NFO Series` is missing from the Agent dropdown, refresh the browser page (P1 Tip) or restart Plex Media
   Server and reload the web app (F2). Requires Plex Media Server **1.43.1 or newer** (P1).
7. Click **Add Library** to save (P1 step 6).
8. **Record the new section id and set `VIBARR_PLEX_VIDEO_SECTION_ID`** to it — the id of the old library is dead
   once it is deleted. Read it from `GET /library/sections` on the Plex server (P7; e.g. `curl -s -H
   "X-Plex-Token: $VIBARR_PLEX_TOKEN" "$VIBARR_PLEX_URL/library/sections" | grep -o 'key="[0-9]*" title="[^"]*"
   type="show"'`), or from the library URL's `source=` parameter (third-party guide; `findings §V6-5.2` step 7).
   Vibarr's optional section refresh (`GET /library/sections/{id}/refresh`, no type parameter) works unchanged
   for the TV section (P6/P7; `findings §V6-5.3`).
9. **First scan:** Plex Web library menu **Scan Library Files** (or wait for Vibarr's next refresh, or
   `POST /api/plex/refresh`).
10. **Verify** (checklist): each `<Artist>` folder appears as a **show** titled by the artist; inside it
    `Season 01` holds one **episode** per video; episode titles are the song titles; episode air dates match the
    release dates; the show shows its poster and background; each episode shows its thumbnail; the show page
    shows the overview/premiered year when `tvshow.nfo` carries them (`findings §V6-5.2` step 9). If a show is
    missing or its NFO is ignored, see §6.7 and `docs/troubleshooting.md`.

**After setup:** new downloads land in the same layout automatically; refresh Plex as usual (§3). Run
`nfo-refresh` after changing `VIBARR_NFO_PROFILE` back and forth; never run `nfo-refresh` with `plex-series` on a
share that is still flat (it refuses and tells you to run `upgrade-share` first).

#### Upgrading an existing v0.6.x share — `upgrade-share`

`upgrade-share` is a sibling of `rename-share` (which is unchanged). It moves an existing v0.6.x share tree into
the series layout in place and prints one JSON line:

```bash
docker exec vibarr python -m vibarr.cli upgrade-share
# {"checked": 2, "moved": 2, "unchanged": 0, "missing": 0, "outside": 0, "conflicts": 0, "sidecars_removed": 8}
```

What it does per obtained video under `VIBARR_MUSICVIDEOS_DIR`:

- moves the media file into `Season 01` under `Artist - S01E<nn> - Song.mp4` **without touching its bytes**;
- writes the series sidecar set — `<episode stem>.nfo` (`<episodedetails>`), `<episode stem>.jpg`, `tvshow.nfo`,
  `poster.jpg`, `fanart.jpg`, `Season 01/Season01.jpg` — through the same writer as download placement and
  `nfo-refresh`;
- renames `.info.json` and `.description` to the new stem;
- removes the superseded old-stem `.nfo`/`.jpg`/`-fanart.jpg`/`-thumb.jpg` and counts them in `sidecars_removed`;
- updates `video.path` and persists the episode number — an existing number never changes, a missing one gets the
  next free number;
- refuses paths outside `VIBARR_MUSICVIDEOS_DIR` (`outside`), never overwrites a collision (`conflicts`; the
  video, its sidecars and the row are left untouched), leaves a missing video untouched (`missing`, its sidecars
  too), and is idempotent (`moved: 0` on a second run); makes no network call and creates no job row;
- keeps a `kodi` folder-level `poster.jpg`/`fanart.jpg` as it is; does not repoint symlink-mode (unsupported)
  album-folder links, and Relink does not either — fix or remove those by hand.

**Back up `/config` and the share first — the command is one-way** (there is no reverse command). `nfo-refresh`
after it is optional and idempotent.

### 6.7 Limitations

- Show title = the artist display name (`tvshow.nfo` `<title>`), while the folder is the sanitised name; the two
  agree except for forbidden characters (OQ2).
- Show/season art is the 16:9 upload thumbnail and is never replaced once present.
- Episode `<showtitle>`, `<uniqueid>` and `<premiered>` are not in Plex's documented episode tag table but are
  written on staff/community evidence (OQ4/OQ5, `findings §V6-1.4`, `§V6-6`).
- The show GUID for a custom `type="vibarr"` uniqueid is unverified live (OQ3).
- The season is always 1; there are no Specials (`Season 00`) and no multi-season numbering.
- Gaps in episode numbering are possible and tolerated.
- A show with 0 episode files is invisible in Plex (OQ7).
- Whether *Use local Assets* must be on for local posters under the NFO Series agent is undocumented — check it
  if posters do not appear (OQ6).
- Changed NFOs for already-scanned shows may need **Refresh Metadata** or a Plex Dance, and local posters may need
  a **Library Scan** (not only a metadata refresh) (`findings §V6-7` item 7, F2/F7).
- Embedded MP4 tags are not preferred over the NFO under the built-in agent (`findings §V6-7` item 11).
- *Syncing Watch State and Ratings* is not supported with this agent (P1). No extras or multi-part files (P1 Known
  Limitations). One episode per video.
- Relinking a series-placed video to a track moves the media (and `.nfo`/`.info.json`/`.description`) but leaves
  the show/season folders and artwork in place — clean up by hand or re-run `nfo-refresh`.

### 6.8 Rollback

Set `VIBARR_NFO_PROFILE=plex` (the movie profile and its sidecar names are unchanged in 0.7.0) or `kodi` for the
default; restore `/config` (the pre-upgrade backup; `episode_number` stays in the old DB harmlessly) and the share
tree from the backup taken before `upgrade-share` — `upgrade-share` has **no reverse command**. If the share was
migrated without a backup, move each `<Artist>/Season 01/<Artist> - S01E<nn> - <Song>.mp4` back to
`<Artist>/<Artist> - <Song>.mp4`, delete the empty `Season 01` folder, update `video.path` or reset it to the
moved path, then run `nfo-refresh` (with `plex`) to re-emit `<movie>` sidecars. Recreate the old Movies-type
Music Videos library (a library's type cannot be changed) with agent `Plex NFO Movie`, delete the TV Shows
library, and reset `VIBARR_PLEX_VIDEO_SECTION_ID`. Never promise a Plex-side effect that was not live-verified.
