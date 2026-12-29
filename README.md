# Needledrop

> [!WARNING]
> **I don't recommend using this.** It's entirely AI-generated slop, it isn't
> polished, and it's only here because I use it myself. It's built around my own
> setup and may break or change at any time without notice.
>
> I'm not accepting issues or pull requests. Fork it if you want to change it.

Search Apple Music, rip it to verified FLAC, and triage what beets makes of
it — from one web page.

```
Download ──► .downloading/<job> ──► inbox/ ──► 30 s quiet ──► beets lookup
 (search)     gamdl + fre:ac → FLAC   moved when                 strong match → applied after a 10 s undo window
                                      every track is there       anything else → Inbox triage
```

It's opinionated: lossless first, FLAC on disk, synced lyrics as `.ttml`
sidecars, MusicBrainz as the main source, and nothing reaches your library
without either a strong match or you saying so.

## What you need

- [wrapper-v2](https://github.com/glomatico/wrapper-v2) running and
  logged in to an Apple Music account with an active subscription.
  Needledrop joins its compose network and talks to `wrapper:80` and
  `wrapper:10020`.
- Docker with Compose.
- Something in front for authentication if it's reachable beyond localhost.
  Needledrop has no logins of its own.

## Quick start

```bash
git clone https://github.com/ingoau/needledrop && cd needledrop
cp .env.example .env        # point MUSIC_PATH at your music
mkdir -p data music beets   # before the first start, so they're yours and not root's
docker compose up -d --build
```

Or skip the build: every push to `main` publishes
`ghcr.io/ingoau/needledrop:edge` (and `:sha-<commit>`), linux/amd64 only.
Put `image: ghcr.io/ingoau/needledrop:edge` in place of `build: .`.

Open http://localhost:8080. Under `MUSIC_PATH` Needledrop uses:

| Folder | |
| --- | --- |
| `.downloading/` | one folder per running job |
| `inbox/` | finished downloads, and anything else you drop in |
| `library/` | where beets files things (the `directory` in its config) |

The beets folder (`BEETS_PATH`) gets a default `config.yaml` on first start:
MusicBrainz + chroma + Spotify + filetote, `move: yes`. Edit it freely.

## Using an existing beets setup

Mount your beets folder as `BEETS_PATH`. Needledrop layers a small overlay on
top (`data/beets-overlay.yaml`): its bundled plugins come first, and a
`library:` path that only exists on the host is pointed at the mounted
folder instead. If your `library.db` stores host paths, mount the music at
the same path inside the container (`MUSIC_MOUNT=$MUSIC_PATH`).

beets is pinned (2.15.0 with filetote, importreplace, pyacoustid) so plugins
built against it keep working. The bundled `searchfix` plugin tidies
MusicBrainz and Spotify queries for Apple Music releases (drops the
" - Single" suffix and requires every search field to match).

## The Inbox

Items are sorted by their best match. The triage view is built for the
keyboard: move with `j`/`k`, flip candidates with `←`/`→`, `a` applies,
`u` imports as-is, `t` switches to single tracks, `i` searches by
MusicBrainz/Spotify ID, `?` shows everything. Every apply — including
automatic ones — waits 10 seconds first, and `Ctrl/⌘+Z` takes it back.

Each candidate shows a beets-style diff of artist, album and every track,
plus the penalties that kept it from being a strong match. Spotify
candidates are penalised in the default config, so they never auto-apply.

## Download history

Tracks Needledrop has downloaded are skipped by later jobs ("already
downloaded"); *Download again* forces them. You can import an existing
history from the Log tab, or:

```bash
docker compose exec needledrop python -m app.history import /data/old.sqlite3
```

Supported: apple-music-to-flac's `download-history.sqlite3` and gamdl's
`--database-path` file.

## Settings

| Variable | Default | |
| --- | --- | --- |
| `MUSIC_PATH` / `MUSIC_MOUNT` | `./music` / `/music` | host folder and where it's mounted |
| `BEETS_PATH` | `./beets` | beets config folder |
| `INBOX_DIR`, `DOWNLOADING_DIR`, `LIBRARY_DIR` | under `MUSIC_MOUNT` | override the layout |
| `AUTO_APPLY` | `true` | `false`: only show matches |
| `UNDO_SECONDS` | `10` | how long an apply can be undone |
| `TAGGER_BUFFER_SECONDS` | `30` | quiet time before an inbox folder is tagged |
| `AUDIO_POLICY` | `prefer-lossless` | or `lossless-only`, `aac-only` |
| `WRAPPER_NETWORK` | `wrapper-v2_default` | wrapper-v2's compose network |
| `PUID` / `PGID` | `1000` | owner of your music files |
| `PORT` / `BIND_ADDRESS` | `8080` / `127.0.0.1` | |
| `LOG_RETENTION_DAYS` | `30` | |
| `NEEDLEDROP_MCP_TOKEN` | unset | enables full access through MCP |

Behind a reverse proxy, see `compose.override.example.yaml`.

## MCP

Needledrop serves Streamable HTTP at `/mcp` when a token is set. **Anyone with
the token can use every tool**, including replacing files, discarding downloads,
and changing library metadata and history. Only share it with trusted clients.
If you used a token with an earlier read-only build, rotate it before upgrading.

| Area | Tools |
| --- | --- |
| Catalog | `search_catalog`, `get_artist`, `get_album`, `get_playlist` |
| Downloads | `download`, `list_downloads`, `get_download`, `retry_download`, `cancel_download`, `release_download`, `discard_download`, `clear_finished_downloads` |
| Inbox | `list_inbox`, `get_inbox_item`, `accept_match`, `import_as_is`, `search_match`, `retag`, `change_grouping`, `check_missing_tracks`, `redownload`, `archive_item`, `archive_duplicates`, `undo` |
| History | `get_history`, `import_history`, `forget_downloads` |
| Diagnostics | `get_status`, `list_events` |

`download` takes an `items` array of Apple Music URLs or objects with `type`
(`song`, `album` or `playlist`) and a string catalog `id`. It returns download
IDs in the same order. Use `list_inbox` for current item IDs and `get_inbox_item`
for candidate IDs and track differences. Refresh the item ID when files change.
The web UI's undo window applies to scheduled inbox actions. Undoing one member
of an archive batch undoes the whole batch.

`import_history` takes a base64-encoded SQLite export in `database_base64`.
The entire JSON request must fit in 4 MiB. Use the web UI for larger files.
Diagnostics summarize errors and omit raw worker logs.

Use `limit` and `offset` to page through downloads, inbox items and catalog results.
Search pages each result type separately, and artist pages each section.
Playlist pages cover the first 300 tracks at most. Check `fetched_count` and
`may_be_truncated` before treating a playlist as complete.

1. Generate a token with `openssl rand -hex 32` and put it in the server's
   `.env` as `NEEDLEDROP_MCP_TOKEN`. Keep it out of proxy labels and URLs.
2. For Traefik, copy the commented MCP labels from `compose.override.example.yaml`
   into your override and uncomment them. Use the UI's hostname and HTTPS
   entrypoint. If the entrypoint sets TLS, omit the `tls=true` label so the
   router inherits that policy. Otherwise match the UI router's TLS settings,
   including any `tls.options` and `tls.certresolver`. Give the MCP router
   higher priority than the UI router and pass `Authorization` through to
   Needledrop. Only the exact path `/mcp` should skip forward auth. Keep it
   on the UI and REST API.
3. Recreate the service with `docker compose up -d`. A POST to `/mcp` without
   credentials should return `401` with `WWW-Authenticate: Bearer`. A redirect
   to the login page means forward auth is still handling that route.
4. Configure your MCP client to send `Authorization: Bearer <token>` on every
   request. Use the URL without a trailing slash. For Codex, set the same
   environment variable in the client process and add this to its config.

```toml
[mcp_servers.needledrop]
url = "https://needledrop.example.org/mcp"
bearer_token_env_var = "NEEDLEDROP_MCP_TOKEN"
```

This setup is for clients that can supply a bearer token directly. Browser
origins are rejected. To rotate or revoke access, replace or remove the token
and recreate the service. The UI and REST API still need their own protection.

## How a download works

`app/rip.py` runs once per job: gamdl fetches and decrypts through
wrapper-v2, then ALAC is decoded with fre:ac (more tolerant of Apple's ALAC
than FFmpeg, which is the fallback) and remuxed to FLAC with the original
tags and artwork. The result must match the source's sample rate, channels,
bit depth and duration, and the audio hash must survive the remux, before
the `.m4a` is deleted. AAC-only tracks stay `.m4a`.
