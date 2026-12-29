"""Exercise the mounted Streamable HTTP endpoint without a live wrapper or workers."""

import asyncio
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import httpx2
from mcp.client import ClientSession
from mcp.client.streamable_http import streamable_http_client

BASE = "https://needledrop.example.org"
TOKEN = "test-token"


class MCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_mcp(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {
            "NEEDLEDROP_MCP_TOKEN": TOKEN, "NEEDLEDROP_DATA": root, "MUSIC_DIR": root,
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
                        await self.check_tools(client, main.catalog)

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
            "VALUES ('1', 1, 2, 'song', '1', 'private', 'failed', 'private', 'private')"
        )
        report = {"stderr": "private", "tasks": [{"candidates": [
            {"title": "Example", "similarity": 0.9, "tracks": ["private"]},
        ]}]}
        db.execute(
            "INSERT INTO inbox (path, first_seen, last_change, fingerprint, status, report) "
            "VALUES ('private', 1, 2, 'hash', 'review', ?)", (json.dumps(report),),
        )

    async def check_tools(self, client, catalog):
        tools = (await client.list_tools()).tools
        self.assertEqual({t.name for t in tools}, {
            "search_catalog", "get_album", "get_artist", "get_playlist",
            "get_status", "list_jobs", "list_inbox", "get_history",
        })
        self.assertTrue(all(t.annotations.read_only_hint for t in tools))

        async def call(name, **args):
            result = await client.call_tool(name, args)
            self.assertFalse(result.is_error, result.content)
            self.assertNotIn("private", str(result))
            return result.structured_content

        self.assertEqual((await call("list_jobs"))["jobs"][0]["status"], "failed")
        self.assertEqual((await call("list_jobs", offset=1))["jobs"], [])
        self.assertEqual((await call("list_inbox"))["items"][0]["matches"][0]["title"], "Example")
        self.assertEqual((await call("get_history"))["tracks"], 1)
        with patch.object(catalog, "status", return_value={"subscription": "private"}):
            self.assertTrue((await call("get_status"))["catalog_ok"])

        song = {"type": "song", "id": "1"}
        with patch.object(catalog, "search", return_value={"song": [song]}):
            data = await call("search_catalog", query="Example", kind="songs")
            self.assertTrue(data["results"]["song"][0]["in_history"])
        with patch.object(catalog, "artist", return_value={"sections": [{"items": []}]}):
            await call("get_artist", artist_id="3")
        with patch.object(catalog, "album", return_value={"album": {}, "tracks": [song]}):
            self.assertEqual((await call("get_album", album_id="2"))["album"]["history_tracks"], 1)
        with patch.object(catalog, "playlist", return_value={"tracks": [song]}):
            await call("get_playlist", playlist_id="pl.123")
        with patch.object(catalog, "album", side_effect=Exception("private")):
            result = await client.call_tool("get_album", {"album_id": "2"})
            self.assertTrue(result.is_error)
            self.assertNotIn("private", str(result))
