"""Download, history and inbox operations shared by the REST and MCP interfaces."""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from . import apple_ids, db, history
from .apple import catalog
from .config import settings
from .downloads import downloads
from .inbox import inbox

router = APIRouter()


# ------------------------------------------------------------------ jobs


class JobItem(BaseModel):
    type: str
    id: str
    url: str
    name: str | None = None
    artist: str | None = None
    album: str | None = None
    album_id: str | None = None
    artwork: str | None = None
    track_count: int | None = None


class JobRequest(BaseModel):
    items: list[JobItem]
    playlist_albums: bool = True
    force: bool = False


@router.post("/api/jobs")
async def create_jobs(request: JobRequest):
    created = []
    for item in request.items:
        if item.type not in ("song", "album", "playlist"):
            raise HTTPException(400, f"Can't download a {item.type}")
        expected = item.track_count
        options: dict[str, Any] = {
            "force": request.force,
            "playlist_albums": request.playlist_albums,
        }
        if item.type == "song":
            expected = 1
            # A song from a one-track single tags fine as an album; one taken
            # out of a bigger album goes in as a singleton.
            album_tracks = None
            if item.album_id:
                try:
                    album_tracks = (await catalog.album(item.album_id))["album"]["track_count"]
                except Exception:
                    pass
            if album_tracks is None:
                album_tracks = 1 if re.search(r"\s-\s(Single|EP)$", item.album or "") else 2
            options["album_track_count"] = album_tracks
            options["album_id"] = item.album_id
        elif item.type == "album":
            try:
                detail = await catalog.album(item.id)
                expected = sum(
                    1 for t in detail["tracks"]
                    if t["type"] == "song" and t["streamable"]
                ) or expected
            except Exception:
                pass
        elif item.type == "playlist" and request.playlist_albums:
            expected = None
        created.append(downloads.create(
            kind=item.type,
            apple_id=item.id,
            url=item.url,
            title=item.name,
            subtitle=item.artist,
            artwork=item.artwork,
            expected_tracks=expected,
            options=options,
        ))
    return {"created": created}


@router.get("/api/jobs")
async def list_jobs():
    jobs = db.query("SELECT * FROM jobs ORDER BY created DESC LIMIT 100")
    for job in jobs:
        meta = json.loads(job.pop("output") or "{}")
        job["options"] = meta.get("options", {})
        job["summary"] = meta.get("summary")
        job["lossy"] = meta.get("lossy") or []
        job["unavailable"] = meta.get("unavailable") or []
        job["tail"] = meta.get("tail") or []
        if job["id"] == downloads.current:
            job["progress"] = {
                k: v for k, v in downloads.progress.items() if k != "summary"
            }
    return {"jobs": jobs}


class JobAction(BaseModel):
    force: bool = False


@router.post("/api/jobs/{job_id}/retry")
async def retry_job(job_id: str, body: JobAction):
    _job_or_404(job_id)
    if not downloads.retry(job_id, force=body.force):
        raise HTTPException(409, "Only failed, partial, cancelled or skipped downloads can be retried")
    return {"ok": True}


@router.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str):
    _job_or_404(job_id)
    await downloads.cancel(job_id)
    return {"ok": True}


@router.post("/api/jobs/{job_id}/release")
async def release_job(job_id: str):
    _job_or_404(job_id)
    moved = await downloads.release(job_id)
    if moved is None:
        raise HTTPException(409, "No stopped download with staged audio to release")
    inbox.poke()
    return {"ok": True, "files_moved": moved}


@router.delete("/api/jobs/{job_id}")
async def delete_job(job_id: str):
    _job_or_404(job_id)
    await downloads.discard(job_id)
    return {"ok": True}


@router.post("/api/jobs/clear")
async def clear_jobs():
    db.execute(
        "DELETE FROM jobs WHERE status IN ('done', 'skipped', 'cancelled')"
    )
    return {"ok": True}


def _job_or_404(job_id: str) -> dict[str, Any]:
    job = db.query_one("SELECT * FROM jobs WHERE id = ?", (job_id,))
    if job is None:
        raise HTTPException(404, "No such job")
    return job


# ------------------------------------------------------------------ history


@router.get("/api/history")
async def history_stats():
    return history.stats()


@router.post("/api/history/import")
async def history_import(request: Request):
    """Body: the raw bytes of a history SQLite file."""
    return await import_history_bytes(await request.body())


async def import_history_bytes(body: bytes):
    if not body:
        raise HTTPException(400, "Upload a history database file")
    upload = settings.data_dir / f"import-{uuid.uuid4().hex}.sqlite3"
    upload.write_bytes(body)
    try:
        return await asyncio.to_thread(history.import_file, str(upload))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    finally:
        upload.unlink(missing_ok=True)


class ForgetRequest(BaseModel):
    media_ids: list[str] = []
    album_id: str | None = None


@router.post("/api/history/forget")
async def history_forget(body: ForgetRequest):
    removed = history.forget(body.media_ids, body.album_id)
    db.log("info", "system", f"Removed {removed} track(s) from the download history")
    return {"removed": removed}


# ------------------------------------------------------------------ inbox


@router.get("/api/inbox")
async def list_inbox():
    rows = db.query("SELECT * FROM inbox")
    root = str(settings.inbox_dir).rstrip("/") + "/"
    for row in rows:
        report = json.loads(row.pop("report") or "null") or {}
        row["relpath"] = row["path"][len(root):] if row["path"].startswith(root) else row["path"]
        row["tasks"] = report.get("tasks") or []
        row["imported"] = report.get("imported") or []
        row["mode"] = report.get("mode")
        row["auto_undone"] = bool(report.get("auto_undone"))
        row["pending"] = json.loads(row["pending"]) if row.get("pending") else None
        best = next((t["candidates"][0] for t in row["tasks"] if t.get("candidates")), None)
        row["best_similarity"] = best["similarity"] if best else None
        if row["status"] == "error":
            row["stderr"] = report.get("stderr")
            row["report_error"] = report.get("error")
    # Triage order: highest match first, unmatched last.
    rows.sort(key=lambda r: (
        r["best_similarity"] is None, -(r["best_similarity"] or 0), -r["last_change"]
    ))
    return {"items": rows, "undo_seconds": settings.undo_seconds}


class InboxAction(BaseModel):
    path: str
    action: str  # apply | asis | search | retag | singletons | albums
    candidate: str | None = None
    search_id: str | None = None
    duplicate_action: str = "skip"


@router.post("/api/inbox/action")
async def inbox_action(body: InboxAction):
    row = db.query_one("SELECT * FROM inbox WHERE path = ?", (body.path,))
    if row is None:
        raise HTTPException(404, "Not in the inbox")
    if row["status"] in ("queued", "tagging", "pending"):
        raise HTTPException(409, "Already being tagged")
    if body.duplicate_action not in ("skip", "keep", "remove", "merge"):
        raise HTTPException(400, "Bad duplicate action")

    result: dict[str, Any] = {"ok": True}
    if body.action == "apply":
        if row["status"] not in ("review", "duplicate", "error"):
            raise HTTPException(409, "Wait for matching to finish before applying a candidate")
        if not body.candidate:
            raise HTTPException(400, "candidate is required")
        report = json.loads(row["report"] or "{}")
        if not any(c["id"] == body.candidate for task in report.get("tasks", [])
                   for c in task.get("candidates", [])):
            raise HTTPException(409, "Match not found. Refresh the item's candidates.")
        result["pending_until"] = inbox.schedule(body.path, {
            "mode": "apply", "candidate": body.candidate,
            "duplicate_action": body.duplicate_action,
            # Apply the candidate only to the files it was matched for.
            "task_paths": _task_paths_for(report, body.candidate),
        })
    elif body.action == "asis":
        result["pending_until"] = inbox.schedule(body.path, {
            "mode": "asis", "duplicate_action": body.duplicate_action,
        })
    elif body.action == "archive":
        result["pending_until"] = inbox.schedule(body.path, {"mode": "archive"})
    elif body.action == "search":
        search_id = _clean_id(body.search_id or "")
        if not search_id:
            raise HTTPException(400, "Give a MusicBrainz or Spotify ID or link")
        inbox.enqueue(body.path, "candidates", manual=True, search_id=search_id)
    elif body.action == "retag":
        inbox.enqueue(body.path, "auto" if settings.auto_apply else "candidates",
                      manual=True)
    elif body.action in ("singletons", "albums"):
        singleton = body.action == "singletons"
        db.update("inbox", "path", body.path, singleton=int(singleton))
        inbox.enqueue(body.path, "candidates", manual=True, singletons=singleton)
    else:
        raise HTTPException(400, "Unknown action")
    db.log("info", "inbox", f"Requested {body.action}: {row['artist']} / {row['album']}",
           ref=body.path,
           details={k: v for k, v in body.model_dump().items() if v and k != "path"})
    return result


@router.post("/api/inbox/archive-duplicates")
async def archive_duplicates():
    """Archive every duplicate in one undoable batch."""
    batch = uuid.uuid4().hex[:8]
    rows = db.query("SELECT * FROM inbox WHERE status = 'duplicate'")
    until = None
    for row in rows:
        until = inbox.schedule(row["path"], {"mode": "archive", "batch": batch})
    if rows:
        db.log("info", "inbox", f"Archiving {len(rows)} duplicates in "
               f"{settings.undo_seconds}s unless undone")
    return {"count": len(rows), "pending_until": until,
            "paths": [r["path"] for r in rows]}


@router.get("/api/inbox/apple")
async def inbox_apple(path: str):
    """Which Apple Music album an inbox folder is, and what it's missing."""
    row = db.query_one("SELECT * FROM inbox WHERE path = ?", (path,))
    if row is None or not os.path.isdir(path):
        raise HTTPException(404, "Not in the inbox")
    found = await asyncio.to_thread(apple_ids.read_folder, path)
    album_id = found["album_id"]
    try:
        if not album_id and found["song_ids"]:
            album_id = (await catalog.song(found["song_ids"][0])).get("album_id")
        if not album_id:
            return {**found, "album": None,
                    "query": " ".join(x for x in (row["artist"], row["album"]) if x)}
        detail = await catalog.album(album_id)
    except Exception as exc:
        raise HTTPException(502, f"Apple Music lookup failed: {exc}")
    have = set(found["song_ids"])
    songs = [t for t in detail["tracks"] if t["type"] == "song" and t["streamable"]]
    missing = [t for t in songs if t["id"] not in have]
    return {
        **found,
        "album": detail["album"],
        "tracks": len(songs),
        # Music videos and unavailable songs are never downloaded; say so.
        "videos": sum(1 for t in detail["tracks"] if t["type"] != "song"),
        "unavailable": sum(1 for t in detail["tracks"] if t["type"] == "song" and not t["streamable"]),
        # Only trustworthy when every file told us its song id.
        "missing": missing if not found["files_without_id"] else None,
    }


class RedownloadRequest(BaseModel):
    path: str
    which: str = "missing"  # missing | album


@router.post("/api/inbox/redownload")
async def inbox_redownload(body: RedownloadRequest):
    info = await inbox_apple(body.path)
    album = info.get("album")
    if not album:
        raise HTTPException(400, "Couldn't tell which Apple Music album this is")
    options: dict[str, Any] = {"force": True, "replace_existing": body.which == "album"}
    if body.which == "missing":
        if not info.get("missing"):
            raise HTTPException(400, "Nothing missing (or the files lack song ids)")
        options["only"] = [t["id"] for t in info["missing"]]
    job_id = downloads.create(
        kind="album", apple_id=album["id"], url=album["url"], title=album["name"],
        subtitle=album["artist"], artwork=album["artwork"],
        expected_tracks=len(options.get("only") or []) or info.get("tracks"),
        options=options,
    )
    return {"job": job_id, "tracks": len(options.get("only") or []) or info.get("tracks")}


class UndoRequest(BaseModel):
    path: str | None = None  # default: the most recent pending action


@router.post("/api/inbox/undo")
async def inbox_undo(body: UndoRequest):
    row = inbox.undo(body.path)
    if row is None:
        raise HTTPException(409, "Nothing to undo (it may already have been applied)")
    restored = db.query_one("SELECT status FROM inbox WHERE path = ?", (row["path"],))
    return {"ok": True, "path": row["path"], "status": restored and restored["status"],
            "undone": row.get("undone", [row["path"]])}


def _task_paths_for(report: dict[str, Any], candidate: str) -> list[str]:
    tasks = [t for t in report.get("tasks") or []
             if any(c.get("id") == candidate for c in t.get("candidates") or [])]
    if not tasks:
        return []
    # Prefer the task this is the top candidate for.
    tasks.sort(key=lambda t: (t["candidates"][0].get("id") != candidate))
    return tasks[0].get("paths") or []


def _clean_id(value: str) -> str:
    """Accept bare IDs or MusicBrainz/Spotify links."""
    value = value.strip()
    match = re.search(
        r"musicbrainz\.org/(?:release|recording)/([0-9a-f-]{36})", value
    ) or re.search(r"open\.spotify\.com/(?:intl-[a-z]+/)?(?:album|track)/([A-Za-z0-9]+)", value) \
        or re.search(r"spotify:(?:album|track):([A-Za-z0-9]+)", value)
    return match.group(1) if match else value


# ------------------------------------------------------------------ log


@router.get("/api/events")
async def events(limit: int = 200, kind: str | None = None, ref: str | None = None):
    return {"events": event_rows(limit, kind, ref or None)}


def event_rows(limit: int, kind: str | None, ref: str | None, item_id: str | None = None):
    sql = "SELECT * FROM events"
    clauses, params = [], []
    if kind:
        clauses.append("kind = ?")
        params.append(kind)
    if ref is not None:
        clauses.append("ref = ?")
        params.append(ref)
    if item_id is not None:
        clauses.append("json_extract(details, '$.inbox_item.item_id') = ?")
        params.append(item_id)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(min(limit, 1000))
    rows = db.query(sql, tuple(params))
    for row in rows:
        row["details"] = json.loads(row["details"]) if row["details"] else None
    return rows
