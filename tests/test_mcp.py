"""Exercise the mounted Streamable HTTP endpoint without a live wrapper or workers."""

import asyncio
import base64
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch

import httpx2
from mcp.client import ClientSession
from mcp.client.streamable_http import streamable_http_client

BASE = "https://needledrop.example.org"
TOKEN = "test-token"


class MCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_mcp(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {
            "NEEDLEDROP_MCP_TOKEN": TOKEN, "NEEDLEDROP_DATA": root, "MUSIC_DIR": root,
            "DOWNLOADING_DIR": os.path.join(root, "staging"), "INBOX_DIR": os.path.join(root, "inbox"),
            "ARCHIVE_DIR": os.path.join(root, "private-archive"),
        }):
            from app import db, main

            self.assertNotIn("NEEDLEDROP_MCP_TOKEN", os.environ)

            async def idle():
                await asyncio.Event().wait()

            with (
                patch.object(db, "_conn", None),
                patch.object(main.beets_setup, "prepare"),
                patch.object(main.downloads, "run", idle),
                patch.object(main.inbox, "run", idle),
            ):
                self.addCleanup(db.conn().close)
                async with main.lifespan(main.app), httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app=main.app), base_url=BASE
                ) as http:
                    await self.check_auth(http)
                    self.seed(db)
                    http.headers["Authorization"] = f"Bearer {TOKEN}"
                    async with (
                        streamable_http_client(f"{BASE}/mcp", http_client=http) as streams,
                        ClientSession(*streams) as client,
                    ):
                        await client.initialize()
                        await self.check_tools(client, main.catalog, http)

    async def check_auth(self, http):
        for method in ("GET", "POST", "DELETE"):
            for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {TOKEN}"}):
                response = await http.request(method, "/mcp", headers=headers)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.headers["www-authenticate"], "Bearer")
        response = await http.post("/mcp", json={}, headers={
            "Authorization": f"Bearer {TOKEN}", "Origin": "https://unrelated.example",
        })
        self.assertEqual(response.status_code, 403)
        self.assertEqual((await http.get("/api/jobs")).status_code, 200)

    def seed(self, db):
        db.execute("INSERT INTO history (media_id, album_id, path, source) VALUES ('1','2','private','job:1')")
        db.execute(
            "INSERT INTO jobs (id, created, updated, kind, apple_id, url, status, output, error) "
            "VALUES ('1', 1, 2, 'song', '1', 'private', 'failed', '{\"tail\":[\"private\"]}', 'private')"
        )
        report = {"stderr": "private", "tasks": [{"paths": ["private"],
            "error": "candidate private not found", "duplicates": [
            {"id": 1, "summary": "Example", "path": "private"},
        ], "candidates": [
            {"id": "example-id", "title": "Example", "similarity": 0.9, "missing_tracks": 1,
             "tracks": [{"title": "Title"}], "missing_tracks_list": [{"title": "Missing"}]},
        ]}]}
        db.execute(
            "INSERT INTO inbox (path, first_seen, last_change, fingerprint, status, report, error, pending) "
            "VALUES ('private', 1, 2, 'hash', 'review', ?, 'private', 'private')", (json.dumps(report),),
        )
        db.execute(
            "INSERT INTO inbox (path, first_seen, last_change, fingerprint, status) "
            "VALUES ('completed', 1, 3, 'hash', 'applied')"
        )

    async def check_tools(self, client, catalog, http):
        tools = (await client.list_tools()).tools
        reads = {
            "search_catalog", "get_album", "get_artist", "get_playlist",
            "get_status", "list_downloads", "get_download", "list_inbox", "get_history",
            "check_missing_tracks", "get_inbox_item", "list_events",
        }
        writes = {
            "download", "retry_download", "cancel_download", "release_download", "discard_download",
            "clear_finished_downloads", "accept_match", "import_as_is", "search_match", "retag",
            "change_grouping", "archive_item", "archive_duplicates", "undo", "redownload",
            "forget_downloads", "import_history",
        }
        self.assertEqual({t.name for t in tools}, reads | writes)
        self.assertEqual({t.name for t in tools if t.annotations.read_only_hint}, reads)
        self.assertTrue(all(t.input_schema.get("additionalProperties") is False for t in tools))
        self.assertEqual({t.name for t in tools if t.annotations.destructive_hint}, {
            "retry_download", "cancel_download", "release_download", "discard_download",
            "clear_finished_downloads", "accept_match", "import_as_is", "retag", "archive_item",
            "archive_duplicates", "undo", "redownload", "forget_downloads",
        })

        async def call(name, **args):
            result = await client.call_tool(name, args)
            self.assertFalse(result.is_error, result.content)
            self.assertNotIn("private", str(result))
            return result.structured_content

        self.assertEqual((await call("list_downloads"))["downloads"][0]["status"], "failed")
        self.assertEqual((await call("list_downloads", offset=1))["downloads"], [])
        items = (await call("list_inbox"))["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["matches"][0]["title"], "Example")
        self.assertEqual((await call("get_history"))["tracks"], 1)
        api = AsyncMock(storefront="au")
        with patch.object(catalog, "api", return_value=api) as get_api:
            self.assertTrue((await call("get_status"))["catalog_ok"])
            api._amp_request.assert_awaited_once_with("/v1/storefronts/au")
            api._amp_request.side_effect = [Exception("expired"), {}]
            self.assertTrue((await call("get_status"))["catalog_ok"])
            get_api.assert_awaited_with(refresh=True)
            api._amp_request.side_effect = Exception("private")
            self.assertFalse((await call("get_status"))["catalog_ok"])

        song = {"type": "song", "id": "1", "artwork": "cover"}
        with patch.object(catalog, "search", return_value={"song": [song]}):
            data = await call("search_catalog", query="Example", kind="songs")
            self.assertTrue(data["results"]["song"][0]["in_history"])
            self.assertNotIn("artwork", data["results"]["song"][0])
            web = (await http.get("/api/search?q=Example")).json()
            self.assertEqual(web["results"]["song"][0]["artwork"], "cover")
        artist = {"artist": {}, "sections": [{"items": [song] * 7}]}
        with patch.object(catalog, "artist", return_value=artist):
            data = await call("get_artist", artist_id="3")
            self.assertEqual(len(data["sections"][0]["items"]), 5)
            web = (await http.get("/api/artist/3")).json()
            self.assertEqual(len(web["sections"][0]["items"]), 7)
        with patch.object(catalog, "album", return_value={"album": {}, "tracks": [song]}):
            self.assertEqual((await call("get_album", album_id="2"))["album"]["history_tracks"], 1)
            web = (await http.get("/api/album/2")).json()
            self.assertEqual(web["album"]["history_tracks"], 1)
        with patch.object(catalog, "playlist", return_value={"playlist": {}, "tracks": [song] * 300}):
            page = await call("get_playlist", playlist_id="pl.123", offset=299)
            self.assertTrue(page["may_be_truncated"])
            self.assertEqual(page["fetched_count"], 300)
            self.assertEqual(len(page["tracks"]), 1)
            web = (await http.get("/api/playlist/pl.123")).json()
            self.assertTrue(web["tracks"][0]["in_history"])
        with patch.object(catalog, "album", side_effect=Exception("private")):
            result = await client.call_tool("get_album", {"album_id": "2"})
            self.assertTrue(result.is_error)
            self.assertNotIn("private", str(result))
            self.assertEqual((await http.get("/api/album/2")).status_code, 502)

        await self.check_downloads(call, client, catalog, http)
        await self.check_inbox(call, client, items[0]["item_id"])
        await self.check_history(call, client)

    async def check_downloads(self, call, client, catalog, http):
        from app import db, operations

        self.assertIn("failure", await call("get_download", download_id="1"))
        song = {"type": "song", "id": "11", "url": "https://music.apple.com/au/song/example/11"}
        album = {"type": "album", "id": "22", "url": "https://music.apple.com/au/album/example/22"}
        playlist = {"type": "playlist", "id": "pl.33", "url": "https://music.apple.com/au/playlist/pl.33"}
        with (
            patch.object(catalog, "song", return_value=song),
            patch.object(catalog, "album", return_value={"album": album, "tracks": []}),
            patch.object(catalog, "playlist", return_value={"playlist": playlist}),
        ):
            invalid = await client.call_tool("download", {"items": [song["url"], "invalid"]})
            self.assertTrue(invalid.is_error)
            self.assertIn("Item 2", invalid.content[0].text)
            self.assertEqual(len((await call("list_downloads"))["downloads"]), 1)
            result = await call("download", items=[
                " http://geo.music.apple.com/au/album/example/22/?i=11#song ",
                {"type": "album", "id": "22"}, {"type": "playlist", "id": "pl.33"},
            ], playlist_albums=False)
            catalog.song.assert_awaited_with("11")
        first, second, third = result["download_ids"]
        web = (await http.get("/api/jobs")).json()["jobs"]
        self.assertFalse(next(j for j in web if j["id"] == third)["options"]["playlist_albums"])
        self.assertEqual((await call("get_download", download_id=first))["status"], "queued")
        self.assertTrue((await client.call_tool("discard_download", {"download_id": first})).is_error)
        self.assertEqual((await call("cancel_download", download_id=first))["status"], "cancelled")
        self.assertEqual((await call("retry_download", download_id=first, force=True))["status"], "queued")
        await call("cancel_download", download_id=first)
        self.assertTrue((await client.call_tool("release_download", {"download_id": first})).is_error)
        self.assertEqual((await call("get_download", download_id=first))["status"], "cancelled")
        staged = operations.downloads.job_dir(first) / "Example"
        staged.mkdir(parents=True)
        (staged / "placeholder.flac").touch()
        released = await call("release_download", download_id=first)
        self.assertEqual(released["files_moved"], 1)
        self.assertEqual(released["status"], "done")
        self.assertEqual((await call("list_inbox"))["items"][0]["download_id"], first)
        db.execute("DELETE FROM inbox WHERE job_id = ?", (first,))
        self.assertTrue((await client.call_tool("retry_download", {"download_id": first})).is_error)
        self.assertEqual((await call("get_download", download_id=first))["status"], "done")
        await call("cancel_download", download_id=second)
        self.assertEqual((await call("discard_download", download_id=second))["status"], "discarded")
        await call("clear_finished_downloads")
        remaining = (await call("list_downloads"))["downloads"]
        self.assertEqual({r["id"] for r in remaining}, {third, "1"})
        db.log("error", "download", "private: connection failed", ref=third, details={"tail": "private"})
        events = await call("list_events", download_id=third)
        self.assertEqual(events["events"][0]["message"], "Connection failed")
        db.log("error", "download", "Failed: No Connection — Band: decode mismatch", ref=third)
        db.log("error", "download", "Track 1440312345: bad duration", ref=third)
        events = await call("list_events", download_id=third, limit=2)
        self.assertTrue(all(e["message"].startswith("Operation failed") for e in events["events"]))
        db.update("jobs", "id", "1", error="Track 1440312345: bad duration")
        self.assertTrue((await call("get_download", download_id="1"))["failure"].startswith("Operation failed"))
        db.update("jobs", "id", "1", error="No Connection: permission denied",
                  output=json.dumps({"failure_reason": "permission denied"}))
        self.assertEqual((await call("get_download", download_id="1"))["failure"],
                         "Filesystem permission denied")

    async def check_inbox(self, call, client, item_id):
        from app import db, operations

        details = await call("get_inbox_item", item_id=item_id, candidate_id="example-id")
        self.assertIn("no longer available", details["tasks"][0]["failure"])
        self.assertEqual(details["tasks"][0]["candidates"][0]["missing_tracks"], 1)
        self.assertEqual(details["tasks"][0]["candidates"][0]["tracks"][0]["title"], "Title")
        invalid = await client.call_tool("accept_match", {"item_id": item_id, "candidate_id": "unknown"})
        self.assertTrue(invalid.is_error)
        result = await call("accept_match", item_id=item_id, candidate_id="example-id")
        self.assertIn("pending_until", result)
        self.assertTrue((await client.call_tool("undo", {"id": "typo"})).is_error)
        self.assertEqual((await call("list_inbox"))["items"][0]["pending"]["mode"], "apply")
        self.assertEqual((await call("undo", item_id=item_id))["undone_count"], 1)
        await call("import_as_is", item_id=item_id)
        await call("undo")
        await call("archive_item", item_id=item_id)
        await call("undo")
        with patch.object(operations.inbox, "enqueue") as enqueue:
            await call("search_match", item_id=item_id, search_id="spotify:album:abc123")
            self.assertEqual(enqueue.call_args.kwargs["search_id"], "abc123")
            await call("retag", item_id=item_id)
            await call("change_grouping", item_id=item_id, grouping="singletons")
            self.assertTrue(enqueue.call_args.kwargs["singletons"])
        info = {
            "album": {"id": "22", "url": "https://music.apple.com/au/album/example/22",
                      "name": "Example", "artist": "Artist", "artwork": None},
            "tracks": 1, "missing": [{"id": "11"}],
        }
        with patch.object(operations, "inbox_apple", return_value=info):
            self.assertEqual((await call("check_missing_tracks", item_id=item_id))["tracks"], 1)
            self.assertEqual((await call("redownload", item_id=item_id))["tracks"], 1)
        with patch.object(operations, "inbox_apple", side_effect=operations.HTTPException(502, "private")):
            failed = await client.call_tool("check_missing_tracks", {"item_id": item_id})
            self.assertIn("Apple Music lookup failed", str(failed.content))
            self.assertNotIn("private", str(failed))
        db.execute("UPDATE inbox SET status = 'duplicate'")
        self.assertEqual((await call("archive_duplicates"))["count"], 2)
        self.assertEqual((await call("undo", item_id=item_id))["undone_count"], 2)
        db.execute("UPDATE inbox SET fingerprint = 'changed'")
        self.assertTrue((await client.call_tool("archive_item", {"item_id": item_id})).is_error)
        db.execute("UPDATE inbox SET status = 'waiting', last_change = 5 WHERE path = 'private'")
        waiting = (await call("list_inbox"))["items"][0]
        self.assertEqual(waiting["matches"], [])
        refused = await client.call_tool("accept_match", {
            "item_id": waiting["item_id"], "candidate_id": "example-id",
        })
        self.assertTrue(refused.is_error)
        await self.check_archive(call, client)

    async def check_archive(self, call, client):
        from app import db, operations

        folder = operations.settings.inbox_dir / "Test"
        folder.mkdir()
        db.execute(
            "INSERT INTO inbox (path, first_seen, last_change, fingerprint, status, artist, album) "
            "VALUES (?, 1, 10, 'hash', 'review', 'Band', 'No Connection')", (str(folder),),
        )
        item_id = (await call("list_inbox"))["items"][0]["item_id"]
        db.log("error", "tagger", "beets failed on No Connection: private", ref=str(folder),
               details={"failure_reason": "permission denied"})
        await call("archive_item", item_id=item_id)
        db.execute("UPDATE inbox SET pending_until = 1 WHERE path = ?", (str(folder),))
        archive = operations.inbox._archive
        started, finish = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()

        def paused_archive(row):
            loop.call_soon_threadsafe(started.set)
            self.assertTrue(finish.wait(timeout=10))
            archive(row)

        with patch.object(operations.inbox, "_archive", paused_archive):
            task = asyncio.create_task(operations.inbox._run_pending())
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                busy = (await call("list_inbox"))["items"][0]
                self.assertEqual(busy["status"], "tagging")
                self.assertTrue((await client.call_tool("undo", {"item_id": item_id})).is_error)
            finally:
                finish.set()
                await task
        self.assertFalse(folder.exists())
        historic = (await call("list_events", item_id=item_id))["events"]
        self.assertTrue(historic[0]["message"].startswith("Archived: "))
        self.assertTrue(all(e["item_id"] == item_id for e in historic))
        failure = next(e for e in historic if e["level"] == "error")
        self.assertEqual(failure["album"], "No Connection")
        self.assertEqual(failure["message"], "Filesystem permission denied")
        db.log("info", "inbox", "Archived: Example → /private/archive")
        events = (await call("list_events", kind="inbox"))["events"]
        self.assertEqual(events[0]["message"], "Archived: Example")
        self.assertTrue(events[1]["message"].startswith("Archived: "))

    async def check_history(self, call, client):
        with sqlite3.connect(":memory:") as source:
            source.execute("CREATE TABLE media (id TEXT PRIMARY KEY, path TEXT)")
            source.execute("INSERT INTO media VALUES ('99', 'private')")
            data = base64.b64encode(source.serialize()).decode()
        source.close()
        self.assertTrue((await client.call_tool("import_history", {"database_base64": "!"})).is_error)
        self.assertEqual((await call("import_history", database_base64=data))["added"], 1)
        self.assertEqual((await call("forget_downloads", song_ids=["99"]))["removed"], 1)
        self.assertEqual((await call("get_history"))["tracks"], 1)
        with sqlite3.connect(":memory:") as source:
            source.execute("CREATE TABLE unrelated (id TEXT)")
            wrong = base64.b64encode(source.serialize()).decode()
        source.close()
        failed = await client.call_tool("import_history", {"database_base64": wrong})
        self.assertTrue(failed.is_error)
        self.assertIn("tracks or media table", str(failed.content))
