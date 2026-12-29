"""Needledrop tools for clients using a full-access bearer token."""

import asyncio
import base64
import json
import logging
import re
import secrets
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import HTTPException
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools import Tool
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from . import db, history, operations, queries
from .apple import URL_RE, catalog
from .downloads import ACTIVE, downloads
from .inbox import inbox

tools: list[Tool] = []


def tool(annotations: ToolAnnotations):
    """Reject typos before the SDK can silently substitute an action's defaults."""
    def register(fn):
        definition = Tool.from_function(fn, annotations=annotations)
        model = definition.fn_metadata.arg_model
        model.model_config["extra"] = "forbid"
        model.model_rebuild(force=True)
        definition.parameters["additionalProperties"] = False
        tools.append(definition)
        return fn
    return register


read_only = ToolAnnotations(read_only_hint=True)
write = ToolAnnotations(read_only_hint=False, destructive_hint=False)
destructive = ToolAnnotations(read_only_hint=False, destructive_hint=True)
CatalogID = Annotated[str, Field(pattern=r"^[0-9]+$", max_length=32)]
PlaylistID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-][A-Za-z0-9._-]*$", max_length=128)]
Limit = Annotated[int, Field(ge=1, le=100)]
Offset = Annotated[int, Field(ge=0, le=2**31 - 1)]
DuplicateAction = Literal["skip", "keep", "remove", "merge"]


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


@tool(read_only)
async def search_catalog(
    query: Annotated[str, Field(min_length=1, max_length=512)],
    kind: Literal["songs", "albums", "artists", "playlists"] | None = None,
    limit: Limit = 5, offset: Offset = 0,
) -> dict[str, Any]:
    """Search Apple Music or resolve a music.apple.com URL. Page each kind within its first 25 hits."""
    data = await _catalog_query(queries.search, query, kind or "songs,albums,artists,playlists")
    return {"results": {key: _page(items, limit, offset) for key, items in data["results"].items()}}


@tool(read_only)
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


@tool(read_only)
async def get_album(album_id: CatalogID, limit: Limit = 20, offset: Offset = 0) -> dict[str, Any]:
    """Get album details and a page of tracks with history flags by Apple Music album ID."""
    return _tracklist(await _catalog_query(queries.album, album_id), "album", limit, offset)


@tool(read_only)
async def get_playlist(playlist_id: PlaylistID, limit: Limit = 20, offset: Offset = 0) -> dict[str, Any]:
    """Get playlist details and a page of tracks within the first 300 fetched from Apple Music."""
    data = await _catalog_query(queries.playlist, playlist_id)
    page = _tracklist(data, "playlist", limit, offset)
    page["may_be_truncated"] = page["fetched_count"] >= 300
    return page


@tool(read_only)
async def get_history() -> dict[str, Any]:
    """Get download history totals, latest completion time (Unix seconds) and counts by source."""
    return history.stats()


@tool(read_only)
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


async def _run(operation, *args):
    """Keep upstream errors, local paths and database internals out of tool results."""
    try:
        return await operation(*args)
    except HTTPException as exc:
        logging.getLogger(__name__).warning("%s failed: HTTP %d", operation.__name__, exc.status_code)
        if operation is operations.import_history_bytes:
            raise ToolError("Expected a SQLite history with a tracks or media table.") from None
        if exc.status_code < 500:
            raise ToolError(exc.detail) from None
        if exc.status_code == 502:
            raise ToolError("Apple Music lookup failed.") from None
    except Exception as exc:
        logging.getLogger(__name__).error("%s failed: %s", operation.__name__, type(exc).__name__)
    if operation is operations.import_history_bytes:
        raise ToolError("Could not read the history database. Check its format and columns.")
    raise ToolError("Operation failed. Check the Needledrop server logs.")


def _fields(row, *keys):
    return {k: row[k] for k in keys if k in row}


def _failure(message: str) -> str:
    """Classify worker failures without returning arbitrary stderr or credentials."""
    for pattern, reason in (
        ("candidate .* not found", "The selected match is no longer available"),
        (r"\b(?:401|403)\b|unauthori[sz]ed|forbidden|subscription", "Account or authorization error"),
        ("timeout|timed out", "Request timed out"),
        ("connection|unreachable|resolve host", "Connection failed"),
        ("not available|unavailable|not streamable", "Content unavailable"),
        ("no space left|disk full", "Insufficient disk space"),
        ("permission denied", "Filesystem permission denied"),
        ("not found|no such file", "Resource not found"),
    ):
        if re.search(pattern, message, re.I):
            return reason
    return "Operation failed. See the web UI for details."


# ------------------------------------------------------------------ downloads


class CatalogItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["album", "song", "playlist"]
    id: PlaylistID


async def _resolve(item: str | CatalogItem) -> operations.JobItem:
    if isinstance(item, str):
        item = item.strip()
        try:
            url = urlsplit(item if "://" in item else "https://" + item)
        except ValueError:
            raise ToolError("Invalid Apple Music URL.") from None
        if url.scheme not in ("http", "https") or url.netloc.lower() not in (
            "music.apple.com", "geo.music.apple.com",
        ):
            raise ToolError("Expected an Apple Music URL.")
        item = url._replace(scheme="https", netloc="music.apple.com",
                            path=url.path.rstrip("/"), fragment="").geturl()
        match = URL_RE.fullmatch(item.removeprefix("https://"))
        if not match or match["type"] not in ("song", "album", "playlist"):
            raise ToolError("Use a music.apple.com song, album or playlist URL.")
        kind, ident = match["type"], match["id"]
    else:
        kind, ident = item.type, item.id
    pattern = r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}" if kind == "playlist" else r"[0-9]{1,32}"
    if not re.fullmatch(pattern, ident):
        raise ToolError(f"Invalid {kind} ID.")
    if isinstance(item, str):
        data = await _run(catalog.resolve, item)
    elif kind == "song":
        data = await _run(catalog.song, ident)
    else:
        lookup = catalog.album if kind == "album" else catalog.playlist
        data = (await _run(lookup, ident))[kind]
    if not data or not data.get("url"):
        raise ToolError("Could not resolve an Apple Music URL for the requested item.")
    return operations.JobItem.model_validate(data)


@tool(write)
async def download(
    items: Annotated[list[str | CatalogItem], Field(min_length=1)],
    playlist_albums: bool = True, force: bool = False,
) -> dict[str, Any]:
    """Queue Apple Music URLs or {type, id} objects. Expand playlists into albums by default.
    Set force to include previously downloaded tracks. Returns download IDs in request order.
    """
    # Resolve the entire batch before queueing anything.
    resolved = []
    for index, item in enumerate(items, 1):
        try:
            resolved.append(await _resolve(item))
        except ToolError as exc:
            raise ToolError(f"Item {index}: {exc}") from None
    request = operations.JobRequest(items=resolved, playlist_albums=playlist_albums, force=force)
    result = await _run(operations.create_jobs, request)
    return {"download_ids": result["created"]}


_DOWNLOAD_FIELDS = (
    "id", "created", "updated", "kind", "apple_id", "title", "subtitle",
    "expected_tracks", "done_tracks", "status",
)


@tool(read_only)
async def list_downloads(limit: Limit = 20, offset: Offset = 0) -> dict[str, Any]:
    """List downloads newest first. Times are Unix seconds. Use get_download for details."""
    return {"downloads": db.query(
        f"SELECT {', '.join(_DOWNLOAD_FIELDS)} FROM jobs ORDER BY created DESC, id LIMIT ? OFFSET ?",
        (limit, offset),
    )}


def _download(download_id: str) -> dict:
    row = db.query_one("SELECT * FROM jobs WHERE id = ?", (download_id,))
    if not row:
        raise ToolError("Download not found.")
    return row


@tool(read_only)
async def get_download(download_id: str) -> dict[str, Any]:
    """Inspect a download's state, track counts, progress and failure category."""
    row = _download(download_id)
    meta = json.loads(row["output"] or "{}")
    result = _fields(row, *_DOWNLOAD_FIELDS)
    result.update(_fields(meta, "returncode", "summary", "lossy", "unavailable"))
    if row["status"] in ("failed", "partial"):
        result["failure"] = _failure(meta.get("failure_reason") or row["error"] or "")
    if downloads.current == download_id:
        result["progress"] = _fields(
            downloads.progress, "current", "total", "done", "skipped", "failed", "albums",
        )
    return result


async def _change_download(download_id: str, operation, *args):
    status = _download(download_id)["status"]
    if operation is operations.cancel_job:
        allowed = status in ("queued", "downloading")
    elif operation is operations.release_job:
        allowed = status in ("failed", "partial", "cancelled")
    else:
        allowed = status not in ACTIVE
    if not allowed:
        raise ToolError(f"Action not available for a {status} download.")
    result = await _run(operation, download_id, *args)
    row = db.query_one("SELECT status FROM jobs WHERE id = ?", (download_id,))
    return {"download_id": download_id, "status": row["status"] if row else "discarded",
            **_fields(result, "files_moved")}


@tool(destructive)
async def retry_download(download_id: str, force: bool = False) -> dict[str, Any]:
    """Retry failed, partial, cancelled or skipped downloads. Force includes tracks in history.
    Retrying an album replacement can overwrite existing inbox files.
    """
    return await _change_download(download_id, operations.retry_job, operations.JobAction(force=force))


@tool(destructive)
async def cancel_download(download_id: str) -> dict[str, Any]:
    """Cancel a queued or running download. A running download may take time to stop."""
    return await _change_download(download_id, operations.cancel_job)


@tool(destructive)
async def release_download(download_id: str) -> dict[str, Any]:
    """Move available files from a stopped download to the inbox, even if incomplete.
    Releasing an album replacement can overwrite existing inbox files.
    """
    return await _change_download(download_id, operations.release_job)


@tool(destructive)
async def discard_download(download_id: str) -> dict[str, Any]:
    """Delete a stopped download, its staged files and, unless done, associated history."""
    return await _change_download(download_id, operations.delete_job)


@tool(destructive)
async def clear_finished_downloads() -> dict[str, Any]:
    """Remove done, skipped and cancelled entries. Staged files and history remain.
    Release or discard cancelled downloads with staged tracks first.
    """
    return await _run(operations.clear_jobs)


# ------------------------------------------------------------------ inbox


def _item(item_id: str) -> dict:
    row = db.query_one("SELECT rowid, * FROM inbox WHERE rowid = ?", (item_id.partition("-")[0],))
    if not row or row["status"] == "applied" or db.inbox_item_id(row) != item_id:
        raise ToolError("Inbox item changed or no longer exists. Refresh list_inbox.")
    return row


def _tasks(row: dict) -> list:
    if row["status"] == "waiting":
        return []
    return (json.loads(row["report"] or "null") or {}).get("tasks") or []


def _item_summary(row: dict) -> dict:
    result = _fields(row, "artist", "album", "track_count", "status", "last_change",
                     "singleton", "lossy_count", "pending_until")
    result["item_id"] = db.inbox_item_id(row)
    result["download_id"] = row["job_id"]
    if row["status"] == "error":
        result["failure"] = _failure(row["error"] or "")
    if row["status"] == "pending" and row["pending"]:
        result["pending"] = _fields(json.loads(row["pending"]), "mode", "candidate", "duplicate_action")
    return result


@tool(read_only)
async def list_inbox(limit: Limit = 20, offset: Offset = 0) -> dict[str, Any]:
    """List outstanding items and top matches. Use item_id for actions. Times are Unix seconds."""
    rows = db.query(
        "SELECT rowid, * FROM inbox WHERE status != 'applied' ORDER BY last_change DESC, path "
        "LIMIT ? OFFSET ?", (limit, offset),
    )
    items = []
    for row in rows:
        item = _item_summary(row)
        item["matches"] = [
            _fields(match, "id", "kind", "artist", "title", "year", "similarity")
            for task in _tasks(row)
            for match in (task.get("candidates") or [])[:1]
        ]
        items.append(item)
    return {"items": items}


@tool(read_only)
async def get_inbox_item(item_id: str, candidate_id: str | None = None) -> dict[str, Any]:
    """Inspect all matches, scores, penalties and duplicates. Pass a candidate ID for track diffs."""
    row = _item(item_id)
    result = _item_summary(row)
    result["tasks"] = []
    for task in _tasks(row):
        detail = _fields(task, "kind", "current", "recommendation", "decision", "items")
        if task.get("error"):
            detail["failure"] = _failure(task["error"])
        detail["duplicates"] = [_fields(d, "id", "summary") for d in task.get("duplicates", [])]
        detail["candidates"] = []
        for candidate in task.get("candidates", []):
            if candidate_id is not None and candidate["id"] != candidate_id:
                continue
            match = _fields(candidate, "id", "kind", "artist", "title", "album", "year", "similarity",
                            "penalties", "track_count", "matched", "extra_items", "missing_tracks",
                            "country", "media", "label", "data_source", "disambig")
            if candidate_id is not None:
                match.update(_fields(candidate, "tracks", "extra_items_list", "missing_tracks_list"))
            detail["candidates"].append(match)
        result["tasks"].append(detail)
    return result


async def _inbox_action(item_id: str, action: str, **options):
    row = _item(item_id)
    body = operations.InboxAction(path=row["path"], action=action, **options)
    return await _run(operations.inbox_action, body)


@tool(destructive)
async def accept_match(
    item_id: str, candidate_id: str, duplicate_action: DuplicateAction = "skip",
) -> dict[str, Any]:
    """Schedule a beets match. For duplicates, remove replaces the existing copy. Undo before pending_until."""
    return await _inbox_action(item_id, "apply", candidate=candidate_id, duplicate_action=duplicate_action)


@tool(destructive)
async def import_as_is(item_id: str, duplicate_action: DuplicateAction = "skip") -> dict[str, Any]:
    """Schedule import with existing tags. For duplicates, remove replaces the existing copy."""
    return await _inbox_action(item_id, "asis", duplicate_action=duplicate_action)


@tool(write)
async def search_match(item_id: str, search_id: str) -> dict[str, Any]:
    """Look up a specific MusicBrainz or Spotify ID or link for an inbox item."""
    return await _inbox_action(item_id, "search", search_id=search_id)


@tool(destructive)
async def retag(item_id: str) -> dict[str, Any]:
    """Repeat matching. Strong matches can be applied automatically if enabled."""
    return await _inbox_action(item_id, "retag")


@tool(write)
async def change_grouping(item_id: str, grouping: Literal["singletons", "albums"]) -> dict[str, Any]:
    """Re-evaluate an inbox item as individual tracks or albums."""
    return await _inbox_action(item_id, grouping)


@tool(destructive)
async def archive_item(item_id: str) -> dict[str, Any]:
    """Schedule moving this inbox item to the archive. Undo before pending_until."""
    return await _inbox_action(item_id, "archive")


@tool(destructive)
async def archive_duplicates() -> dict[str, Any]:
    """Schedule all inbox duplicates for archiving as a single undoable batch."""
    result = await _run(operations.archive_duplicates)
    return _fields(result, "count", "pending_until")


@tool(destructive)
async def undo(item_id: str | None = None) -> dict[str, Any]:
    """Undo a pending action or the newest one if omitted. Undoes the whole batch for a batch item."""
    body = operations.UndoRequest(path=_item(item_id)["path"] if item_id is not None else None)
    result = await _run(operations.inbox_undo, body)
    return {"ok": True, "status": result["status"], "undone_count": len(result["undone"])}


@tool(read_only)
async def check_missing_tracks(item_id: str) -> dict[str, Any]:
    """Compare inbox tags to Apple Music. A null missing list means the comparison is inconclusive."""
    data = (await _run(operations.inbox_apple, _item(item_id)["path"])).copy()
    if data.get("album"):
        data["album"] = _compact(data["album"])
    if data.get("missing"):
        data["missing"] = [_compact(track) for track in data["missing"]]
    return data


@tool(destructive)
async def redownload(item_id: str, which: Literal["missing", "album"] = "missing") -> dict[str, Any]:
    """Queue missing tracks only, or replace the entire album if which is album."""
    body = operations.RedownloadRequest(path=_item(item_id)["path"], which=which)
    result = await _run(operations.inbox_redownload, body)
    return {"download_id": result["job"], "tracks": result["tracks"]}


# ------------------------------------------------------------------ history and events


@tool(destructive)
async def forget_downloads(
    song_ids: list[CatalogID] | None = None, album_id: CatalogID | None = None,
) -> dict[str, Any]:
    """Forget song IDs or an album ID in download history. Does not delete audio files."""
    if not song_ids and not album_id:
        raise ToolError("Specify song_ids or album_id.")
    body = operations.ForgetRequest(media_ids=song_ids or [], album_id=album_id)
    return await _run(operations.history_forget, body)


@tool(write)
async def import_history(database_base64: str) -> dict[str, Any]:
    """Merge a base64-encoded SQLite history export from gamdl or apple-music-to-flac."""
    try:
        data = base64.b64decode(database_base64, validate=True)
    except ValueError:
        raise ToolError("Expected base64-encoded SQLite data.") from None
    if not data.startswith(b"SQLite format 3\x00"):
        raise ToolError("Expected a SQLite history database.")
    return await _run(operations.import_history_bytes, data)


@tool(read_only)
async def list_events(
    kind: Literal["download", "inbox", "tagger", "system"] | None = None,
    download_id: str | None = None, item_id: str | None = None, limit: Limit = 20,
) -> dict[str, Any]:
    """Inspect recent activity and error categories. Filter by kind, download ID or inbox item ID."""
    if download_id is not None and item_id is not None:
        raise ToolError("Choose a download or an inbox item, not both.")
    events = []
    for row in operations.event_rows(limit, kind, download_id, item_id):
        event = _fields(row, "id", "ts", "kind", "level")
        details = row["details"] if isinstance(row["details"], dict) else {}
        if item := details.get("inbox_item"):
            event.update(_fields(item, "item_id", "artist", "album"))
        message = row["message"]
        if row["level"] == "error" or message.startswith("Apply did not import"):
            # Older events combine the label and error in one string.
            message = _failure(details.get("failure_reason") or message.rpartition(": ")[2])
        elif message.startswith("Archived: "):
            # Older releases included the absolute destination in the message.
            message = message.partition(" → /")[0]
        event["message"] = message[:500]
        if row["kind"] == "download":
            event["download_id"] = row["ref"]
            if details.get("title"):
                event["title"] = details["title"]
        events.append(event)
    return {"events": events}


# Version of this MCP implementation, independent of the container tag.
server = MCPServer("Needledrop", tools=tools, version="1.0.0", log_level="WARNING")
