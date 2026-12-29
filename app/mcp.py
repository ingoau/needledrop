"""Read-only MCP tools for clients using a preconfigured bearer token."""

import json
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

server = MCPServer("Needledrop")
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
    except Exception:
        # Upstream exceptions can include URLs and account details.
        raise ToolError("Apple Music lookup failed. Check the query and catalog connection.") from None


@server.tool(annotations=read_only)
async def search_catalog(
    query: Annotated[str, Field(min_length=1, max_length=512)],
    kind: Literal["songs", "albums", "artists", "playlists"] | None = None,
) -> dict[str, Any]:
    """Search Apple Music by text or resolve a music.apple.com URL. Includes history flags."""
    return await _catalog_query(queries.search, query, kind or "songs,albums,artists,playlists")


@server.tool(annotations=read_only)
async def get_artist(artist_id: CatalogID) -> dict[str, Any]:
    """Get an Apple Music artist's releases and top songs by catalog ID."""
    return await _catalog_query(queries.artist, artist_id)


@server.tool(annotations=read_only)
async def get_album(album_id: CatalogID) -> dict[str, Any]:
    """Get album details, tracks and history flags by Apple Music album ID."""
    return await _catalog_query(queries.album, album_id)


@server.tool(annotations=read_only)
async def get_playlist(playlist_id: PlaylistID) -> dict[str, Any]:
    """Get playlist details and tracks by Apple Music playlist ID."""
    return await _catalog_query(queries.playlist, playlist_id)


@server.tool(annotations=read_only)
async def list_jobs(limit: Limit = 20, offset: Offset = 0) -> dict[str, Any]:
    """List jobs and track counts, newest first."""
    return {"jobs": db.query(
        "SELECT id, created, updated, kind, apple_id, title, subtitle, expected_tracks, "
        "done_tracks, status FROM jobs ORDER BY created DESC, id LIMIT ? OFFSET ?",
        (limit, offset),
    )}


@server.tool(annotations=read_only)
async def list_inbox(limit: Limit = 20, offset: Offset = 0) -> dict[str, Any]:
    """List outstanding inbox items and the top beets match for each task, newest first."""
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
    """Get download history totals, latest completion time and counts by source."""
    return history.stats()


@server.tool(annotations=read_only)
async def get_status() -> dict[str, Any]:
    """Check catalog availability, worker activity and inbox counts."""
    try:
        await catalog.status()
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
