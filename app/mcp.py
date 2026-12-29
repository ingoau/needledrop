"""Read-only MCP tools for clients using a preconfigured bearer token."""

import asyncio
import json
import logging
import secrets
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations
from pydantic import Field
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from . import db, history, queries
from .apple import catalog
from .downloads import downloads
from .inbox import inbox

# Version of this MCP implementation, independent of the container tag.
server = MCPServer("Needledrop", version="1.0.0", log_level="WARNING")
read_only = ToolAnnotations(read_only_hint=True)
CatalogID = Annotated[str, Field(pattern=r"^[0-9]+$", max_length=32)]
PlaylistID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-][A-Za-z0-9._-]*$", max_length=128)]
Limit = Annotated[int, Field(ge=1, le=100)]
Offset = Annotated[int, Field(ge=0, le=2**31 - 1)]


class MCPEndpoint:
    """Authenticate before the SDK handles any HTTP method or request body."""

    def __init__(self, token: str):
        self.token = token.encode()
        self.app = server.streamable_http_app(
            stateless_http=True,
            json_response=True,
            # Traefik matches Host. Keep the SDK's Origin check (no browser origins).
            transport_security=TransportSecuritySettings(validate_host=False),
        )

    def run(self):
        return server.session_manager.run()

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        headers = Headers(scope=scope).getlist("authorization")
        scheme, _, value = headers[0].partition(" ") if len(headers) == 1 else ("", "", "")
        if scheme.lower() != "bearer" or not secrets.compare_digest(value.encode("latin-1"), self.token):
            response = Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


async def _catalog_query(func, *args):
    try:
        return await func(*args)
    except queries.CatalogError:
        # Upstream exceptions can include URLs and account details.
        raise ToolError("Apple Music lookup failed. Check the query and catalog connection.") from None
    except Exception as exc:
        logging.getLogger(__name__).error("Local catalog query failed: %s", type(exc).__name__)
        raise ToolError("Could not read local history.") from None


def _compact(item: dict) -> dict:
    return {k: v for k, v in item.items() if k != "artwork" and v is not None}


def _page(items: list[dict], limit: int, offset: int) -> list[dict]:
    return [_compact(item) for item in items[offset:offset + limit]]


def _tracklist(data: dict, kind: str, limit: int, offset: int) -> dict:
    tracks = data["tracks"]
    return {
        kind: _compact(data[kind]),
        "tracks": _page(tracks, limit, offset),
        "fetched_count": len(tracks),
        "offset": offset,
    }


@server.tool(annotations=read_only)
async def search_catalog(
    query: Annotated[str, Field(min_length=1, max_length=512)],
    kind: Literal["songs", "albums", "artists", "playlists"] | None = None,
    limit: Limit = 5, offset: Offset = 0,
) -> dict[str, Any]:
    """Search Apple Music or resolve a music.apple.com URL. Page each kind within its first 25 hits."""
    data = await _catalog_query(queries.search, query, kind or "songs,albums,artists,playlists")
    return {"results": {key: _page(items, limit, offset) for key, items in data["results"].items()}}


@server.tool(annotations=read_only)
async def get_artist(artist_id: CatalogID, limit: Limit = 5, offset: Offset = 0) -> dict[str, Any]:
    """Get releases and top songs by Apple Music artist ID. Pagination applies to each section."""
    data = await _catalog_query(queries.artist, artist_id)
    return {
        "artist": _compact(data["artist"]),
        "sections": [
            {**s, "fetched_count": len(s["items"]), "items": _page(s["items"], limit, offset)}
            for s in data["sections"]
        ],
    }


@server.tool(annotations=read_only)
async def get_album(album_id: CatalogID, limit: Limit = 20, offset: Offset = 0) -> dict[str, Any]:
    """Get album details and a page of tracks with history flags by Apple Music album ID."""
    return _tracklist(await _catalog_query(queries.album, album_id), "album", limit, offset)


@server.tool(annotations=read_only)
async def get_playlist(playlist_id: PlaylistID, limit: Limit = 20, offset: Offset = 0) -> dict[str, Any]:
    """Get playlist details and a page of tracks within the first 300 fetched from Apple Music."""
    data = await _catalog_query(queries.playlist, playlist_id)
    page = _tracklist(data, "playlist", limit, offset)
    page["may_be_truncated"] = page["fetched_count"] >= 300
    return page


@server.tool(annotations=read_only)
async def list_jobs(limit: Limit = 20, offset: Offset = 0) -> dict[str, Any]:
    """List jobs newest first. Times are Unix seconds. See the web UI for failure details."""
    return {"jobs": db.query(
        "SELECT id, created, updated, kind, apple_id, title, subtitle, expected_tracks, "
        "done_tracks, status FROM jobs ORDER BY created DESC, id LIMIT ? OFFSET ?",
        (limit, offset),
    )}


@server.tool(annotations=read_only)
async def list_inbox(limit: Limit = 20, offset: Offset = 0) -> dict[str, Any]:
    """List outstanding items and top matches. Times are Unix seconds. See the UI for errors."""
    items = db.query(
        "SELECT artist, album, track_count, status, last_change, job_id, report FROM inbox "
        "WHERE status != 'applied' ORDER BY last_change DESC, path LIMIT ? OFFSET ?",
        (limit, offset),
    )
    for item in items:
        report = json.loads(item.pop("report") or "null") or {}
        item["matches"] = [
            {key: match.get(key) for key in ("id", "kind", "artist", "title", "year", "similarity")}
            for task in report.get("tasks") or []
            for match in (task.get("candidates") or [])[:1]
        ]
    return {"items": items}


@server.tool(annotations=read_only)
async def get_history() -> dict[str, Any]:
    """Get download history totals, latest completion time (Unix seconds) and counts by source."""
    return history.stats()


@server.tool(annotations=read_only)
async def get_status() -> dict[str, Any]:
    """Check catalog availability, worker activity and inbox counts."""
    try:
        async with asyncio.timeout(5):
            await catalog.check_storefront()
        catalog_ok = True
    except Exception:
        catalog_ok = False
    return {
        "catalog_ok": catalog_ok,
        "downloading": downloads.current is not None,
        "tagging": inbox.current is not None,
        "tag_queue": inbox.queue.qsize(),
        "inbox_counts": queries.inbox_counts(),
    }
