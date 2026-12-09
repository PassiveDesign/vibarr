# Vibarr

Artist-first archiver for **official music videos**: it follows the artists in your music library (Lidarr or Plex),
finds their official videos on YouTube, downloads them with yt-dlp, and lays them out so Plex indexes them as
music videos with per-song metadata.

Status: early development. The build brief that defines v0.1.0 is [`BRIEF.md`](BRIEF.md). Milestone M0 (skeleton,
configuration, database, container image, CI) is complete; the import, discovery, download and Plex-refresh
milestones follow.

## What it will do

- Subscribe to artists the way Lidarr does — no hand-maintained channel lists.
- Resolve each artist's official / VEVO / label channels, with per-artist overrides.
- Identify official music videos (YouTube Music `OMV`, IMVDb sources, channel playlists), score every candidate,
  and hold anything uncertain in a review queue.
- Download H.264 + AAC MP4s that direct-play on Apple TV, iOS and Android TV.
- Match each video to the track it belongs to, then name and place it exactly as Plex expects
  (`Track_Filename - Title-video.mp4` inline, or a global music-video folder).
- Write NFO + artwork, refresh the Plex artist, and expose a metadata API for an optional Plex scanner/agent.

## Run it

```bash
docker build -t vibarr .
docker run --rm -d --name vibarr -p 8484:8484 -v /your/config:/config vibarr
curl -fsS localhost:8484/api/health
```

`/api/health` is open (the container healthcheck uses it); every other API route needs
`X-Api-Key: $VIBARR_API_KEY`. All configuration is environment-only — start from
[`.env.example`](.env.example). The container starts as root, takes ownership of `/config`, then drops the service
process to `VIBARR_PUID:VIBARR_PGID` (defaults `1000:1000`); the music library is never re-permissioned.

## Develop

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
ruff check . && ruff format --check .
mypy --strict vibarr
pytest -q
# any non-empty value works locally; use a real key anywhere else
VIBARR_API_KEY=dev python -m vibarr.cli serve
```

Python 3.12+. SQLite lives at `VIBARR_DB_PATH` (default `/config/vibarr.db`) and migrations run at start-up.
Layout: `vibarr/api` (FastAPI), `vibarr/config.py` (the one env entry point), `vibarr/db.py` + `vibarr/migrations`
(forward-only SQL), `vibarr/storage.py` (atomic `.part` writes) and `vibarr/cli.py` (subcommands).

## Licence

MIT — see [`LICENSE`](LICENSE).
