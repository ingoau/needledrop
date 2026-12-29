"""Catalog and inbox queries shared by the web UI and MCP."""

from . import db, history
from .apple import catalog


class CatalogError(Exception):
    """An upstream catalog failure, distinct from a local history failure."""


async def _lookup(func, *args):
    try:
        return await func(*args)
    except Exception as exc:
        raise CatalogError(str(exc)) from exc


def inbox_counts() -> dict[str, int]:
    return {
        row["status"]: row["n"]
        for row in db.query("SELECT status, COUNT(*) AS n FROM inbox GROUP BY status")
    }


async def search(q: str, types: str) -> dict:
    q = q.strip()
    if not q:
        return {"results": {}}
    if "music.apple.com" in q:
        item = await _lookup(catalog.resolve, q)
        results = {item["type"]: [item]} if item else {}
    else:
        results = await _lookup(catalog.search, q, types)
    for items in results.values():
        history.annotate(items)
    return {"results": results}


async def artist(artist_id: str) -> dict:
    data = await _lookup(catalog.artist, artist_id)
    for section in data["sections"]:
        history.annotate(section["items"])
    return data


async def album(album_id: str) -> dict:
    data = await _lookup(catalog.album, album_id)
    history.annotate(data["tracks"])
    # A track may be in the history under another release's album id.
    data["album"]["history_tracks"] = sum(1 for t in data["tracks"] if t.get("in_history"))
    return data


async def playlist(playlist_id: str) -> dict:
    data = await _lookup(catalog.playlist, playlist_id)
    history.annotate(data["tracks"])
    return data
