"""Needledrop web app: search Apple Music, rip it, and triage the inbox."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from . import beets_setup, db, operations, queries
from .apple import catalog
from .config import settings
from .downloads import downloads
from .inbox import inbox

STATIC = Path(__file__).parent / "static"

# Keep the bearer token out of the environment inherited by worker subprocesses.
mcp_endpoint = None
if token := os.environ.pop("NEEDLEDROP_MCP_TOKEN", "").strip():
    from .mcp import MCPEndpoint

    mcp_endpoint = MCPEndpoint(token)
    del token


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.conn()
    for folder in (settings.inbox_dir, settings.downloading_dir):
        folder.mkdir(parents=True, exist_ok=True)
    beets_setup.prepare()
    db.log("info", "system", "Needledrop started")
    async with mcp_endpoint.run() if mcp_endpoint else nullcontext():
        tasks = [asyncio.create_task(downloads.run()), asyncio.create_task(inbox.run())]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()


app = FastAPI(title="Needledrop", lifespan=lifespan)
app.include_router(operations.router)
if mcp_endpoint:
    app.add_route("/mcp", mcp_endpoint)


# ------------------------------------------------------------------ catalog


@app.get("/api/status")
async def status() -> dict[str, Any]:
    try:
        account = await catalog.status()
        account["ok"] = True
    except Exception as exc:
        account = {"ok": False, "error": str(exc)}
    return {
        "account": account,
        "auto_apply": settings.auto_apply,
        "buffer_seconds": settings.tagger_buffer_seconds,
        "log_retention_days": settings.log_retention_days,
        "archive_dir": str(settings.archive_dir),
        "inbox_dir": str(settings.inbox_dir),
        "downloading": downloads.current,
        "tagging": inbox.current,
        "tag_queue": inbox.queue.qsize(),
        "inbox_counts": queries.inbox_counts(),
    }


@app.get("/api/search")
async def search(q: str, types: str = "songs,albums,artists,playlists"):
    try:
        return await queries.search(q, types)
    except queries.CatalogError as exc:
        raise HTTPException(502, f"Apple Music search failed: {exc}")


@app.get("/api/artist/{artist_id}")
async def artist(artist_id: str):
    return await _catalog_call(queries.artist, artist_id)


@app.get("/api/album/{album_id}")
async def album(album_id: str):
    return await _catalog_call(queries.album, album_id)


@app.get("/api/playlist/{playlist_id}")
async def playlist(playlist_id: str):
    return await _catalog_call(queries.playlist, playlist_id)


async def _catalog_call(func, ident: str):
    try:
        return await func(ident)
    except queries.CatalogError as exc:
        raise HTTPException(502, f"Apple Music lookup failed: {exc}")


# ------------------------------------------------------------------ UI


def _asset_version() -> str:
    digest = hashlib.sha1()
    for name in sorted(p.name for p in STATIC.iterdir() if p.is_file()):
        digest.update((STATIC / name).read_bytes())
    return digest.hexdigest()[:10]


ASSET_VERSION = _asset_version()
INDEX_HTML = re.sub(
    r'(static/[\w.-]+\.(?:js|css|svg))"',
    rf'\1?v={ASSET_VERSION}"',
    (STATIC / "index.html").read_text(),
)


@app.get("/")
async def index():
    # Always revalidate the page; its asset URLs change with every release.
    return HTMLResponse(INDEX_HTML, headers={"Cache-Control": "no-cache"})


@app.middleware("http")
async def static_cache(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = (
            "public, max-age=31536000, immutable"
            if request.query_params.get("v") == ASSET_VERSION
            else "no-cache"
        )
    return response


app.mount("/static", StaticFiles(directory=STATIC), name="static")
