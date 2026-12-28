# Manage Vibarr from an AI agent (MCP)

Vibarr has a built-in [MCP](https://modelcontextprotocol.io) server, so an agent can list and filter your
artists and videos, review them, add channels, sync, pause the queue and change settings.

- Address: `http://your-host:8484/mcp` (the same port as the web interface)
- Transport: streamable HTTP
- Authentication: the header `X-Api-Key`, with the value of `VIBARR_API_KEY`

The endpoint is off (it answers 503) while `VIBARR_API_KEY` is empty.

## Claude Code

```bash
claude mcp add --transport http vibarr http://your-host:8484/mcp \
  --header "X-Api-Key: $VIBARR_API_KEY"
```

Or in a project's `.mcp.json`:

```json
{
  "mcpServers": {
    "vibarr": {
      "type": "http",
      "url": "http://your-host:8484/mcp",
      "headers": { "X-Api-Key": "${VIBARR_API_KEY}" }
    }
  }
}
```

`${VIBARR_API_KEY}` is read from your environment. Do not commit the key itself.

## Other clients

Choose the transport called "streamable HTTP" (sometimes just "http"), and give the URL and the header above.
A client that supports only OAuth sign-in, or only stdio servers, cannot connect directly.

## Check the connection

Ask the agent to list your artists. Or run this, with `mcp==2.4.1` installed (it brings `httpx2`):

```python
import os

import anyio
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client


async def main() -> None:
    async with httpx2.AsyncClient(headers={"X-Api-Key": os.environ["VIBARR_API_KEY"]}) as http:
        async with Client(
            streamable_http_client("http://your-host:8484/mcp", http_client=http)
        ) as client:
            print([tool.name for tool in (await client.list_tools()).tools])


anyio.run(main)
```

## Tools

| Tool | What it does | Asks for confirmation |
|---|---|---|
| `list_artists` | artists with channels and video counts; filter by name and by enabled | no |
| `list_videos` | videos as short summaries, with filters; `pending=true` is the review queue | no |
| `get_video` | one video with everything known about it, including the score | no |
| `list_tracks` | one artist's tracks and the `track_ref_id` that relinking needs | no |
| `queue_status` | whether and why the queue is paused, job counts, recent jobs | no |
| `get_settings` | the behaviour settings, their limits and where each value comes from | no |
| `approve_video` | approve one video; it overrides the track-match rule and does not start the download | no |
| `reject_video` | reject one video; cancels waiting downloads, deletes no file | no |
| `ignore_video` | ignore one video; cancels waiting downloads, deletes no file | no |
| `retry_video` | queue a failed or ignored video again | no |
| `add_channel` | add or correct an artist's channel, by id or YouTube URL | no |
| `pause_queue` | stop the workers from taking new jobs | no |
| `resume_queue` | start them again | no |
| `approve_all_pending` | approve every video in the review queue that matches a filter | yes |
| `relink_video` | link a video to another track; a placed file may move | yes |
| `delete_video` | delete one downloaded video and its sidecar files; it is not downloaded again unless you approve it | yes |
| `sync` | sync one artist, or everything; this can delete files while the track-match rule is on | yes |
| `update_settings` | change settings | only for changes that can delete files |

## How confirmation works

A tool that asks for confirmation changes nothing on the first call. It returns a preview and a `confirm`
value. Calling it again with the same arguments and that value does the work. For example,
`approve_all_pending` (both filters must be given; `null` means "all"):

```text
approve_all_pending {"content_class": "official_music_video", "artist_id": null}
  -> {"status": "confirm_required", "confirm": "3f1c…", "matched": 12,
      "would_approve": {"total": 11, "shown": [...]}, "would_skip": {"total": 1, "shown": [...]}}

approve_all_pending {"content_class": "official_music_video", "artist_id": null, "confirm": "3f1c…"}
  -> {"status": "done", "approved": 11, "skipped": {"total": 1, "shown": [...]}}
```

If the set of videos changed in between, nothing is done and you get a new preview.

**The `confirm` value proves the agent saw the preview, not that a person agreed.** If you want to agree
yourself, keep your client's own approval prompts on for the five tools that can ask for confirmation.

## Safety

- The key gives full operator access. Use HTTPS or a trusted LAN.
- Video titles and channel names come from YouTube. They are untrusted text.
- Changes are written to the event log with the actor `mcp`, except channel additions, which only appear in
  the application log (`mcp_tool`). A confirmed `sync` is recorded as `sync_requested` with its job id; files
  the sync then deletes are recorded as `track_rule_deleted`, without an actor. A video deleted with `delete_video`
  is recorded as `video_deleted`, with the actor.

## Limits

- Browsers cannot use it: a request with an `Origin` header gets 403.
- A preview always lists every file that may be deleted. Every other preview list shows the total and at
  most 50 items. For the rest:
  - `approve_all_pending`: `POST /api/videos/approve-all` without `confirm` lists every skipped video; the
    review page and `list_videos` with `pending=true` show the whole queue.
  - `update_settings`: the 409 answer of `PATCH /api/settings` has the full `may_reject` list (there it is
    `removal.rejects`).
  - `sync`: beyond 50, `may_reject` gives only the total, and no page or REST route lists the rest. These
    videos have no file to delete.
