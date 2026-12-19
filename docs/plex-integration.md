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
placed in the global layout and marked `unlinked` instead, and only moves inline after you relink it to a track.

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

Use global mode when the music share is read-only for the Vibarr user, or when you keep videos off the music
disks entirely.

### Symlink

`symlink` stores the file once (global layout) and places a symlink with the inline name beside the track. It
ships because it is the only way to satisfy both schemes at once, but Plex's handling of symlinked media
depends on the server configuration and has **not been verified on every platform** — prefer `inline` or
`global`.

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

Per-artist switches live in `artist.content_types` (JSON). Detection comes from the upload title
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

1. `ls` the artist directory — the video file is there with the type-token suffix inline, without it in the share.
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
  the video was placed, relink or re-place the video.
- **Global mode, nothing at all.** Plex's global music video path is unset — that setting must point at the
  music-video share before the folder is scanned at all.

---

## 5. Plex metadata for the Music Videos library (Plex NFO Movie)

A Movies-type library pointed at the music-videos share — the **Music Videos** library — can take its metadata
from Plex's first-party **Plex NFO Movie** agent (`tv.plex.agents.nfo.movie`). Vibarr writes the sidecars it
reads; no plugin, custom agent or scanner bundle is involved, and Vibarr never writes to Plex beyond the two
refresh calls in §3 plus the optional section scan below.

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
- **`rename-share` renames only files inside `VIBARR_MUSICVIDEOS_DIR`.** It does not repoint symlink-mode links in
  album folders (relink or re-place those), and the rename is one-way: there is no reverse command.
- **Nothing is deleted.** Files written by earlier releases stay in place; `nfo-refresh` never removes anything.
