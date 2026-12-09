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
<GlobalFolder>/<Artist>/<Artist> - <Descriptive name>-<Type>.mp4
```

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

The token is written explicitly on every file. Omitting it makes Plex default to `-video`, but Vibarr never
relies on that.

| Vibarr `content_type` | Filename token | Default per artist |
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

1. `ls` the artist directory — the video file is there with the token suffix.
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
  vs "Plex Music" the result can differ.
- **Video shows as a separate "movie".** The token is missing or the file is not inside the music library tree
  Plex scans. Inline mode requires the file to sit in a directory that already contains a track by that artist.
- **Inline video ignored.** The prefix must be the *exact* track filename stem. If Lidarr renamed tracks after
  the video was placed, relink or re-place the video.
- **Global mode, nothing at all.** Plex's global music video path is unset — that setting must point at the
  music-video share before the folder is scanned at all.
