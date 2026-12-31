"""Router 内部音乐接口。只用临时歌单、模拟音箱和内存 ASGI 请求。"""
import asyncio
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import httpx

from configuration import DIALOGUE, PERMISSIONS
from main import make_app
from tests.fixtures import Fixtures
from tools import discovery, songloft


STATUS = "/v1/music/status"
LIBRARY = "/v1/music/library"
ACTION = "/v1/music/action"
QUERY = {"playlist": "Music", "query": ""}
TOKEN = "router-test"
BINDING = {"account_id": "private-a", "device_id": "private-d", "token": "private-t"}


class MusicHTTPTests(Fixtures, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(songloft, "DB", root / "songs.db"))
        self.enterContext(patch.object(songloft, "BINDING", root / "no-binding"))
        self.enterContext(patch("httpx.AsyncHTTPTransport.handle_async_request", side_effect=AssertionError))
        self.enterContext(patch("tools.control.run", side_effect=AssertionError))
        self.db = sqlite3.connect(songloft.DB)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE playlists(id,name,type);
            CREATE TABLE playlist_songs(id,playlist_id,song_id,position);
            CREATE TABLE songs(id,title,artist,type,is_video);
            INSERT INTO playlists VALUES(4,'Music','normal'),(1,'收藏','normal');
        """)
        self.db.executemany("INSERT INTO songs VALUES(?,?,'歌手甲','local',0)",
                            [(n, f"春风{n}") for n in range(1, 22)])
        self.db.execute("INSERT INTO playlist_songs SELECT id,4,id,id FROM songs")
        self.db.commit()
        self.calls = []
        self.writes = []
        self.state = "playing"
        self.write_timeout = False
        self.app = make_app({"path": "/test", "token": TOKEN}, httpx.MockTransport(self.player))
        self.http = await self.client("127.0.0.1")

    async def client(self, host):
        return await self.enterAsyncContext(httpx.AsyncClient(
            base_url="http://127.0.0.1", transport=httpx.ASGITransport(app=self.app, client=(host, 49152)),
            headers={"Authorization": "Bearer " + TOKEN}))

    def player(self, request):
        self.calls.append(request)
        self.assertEqual(request.headers["Authorization"], "Bearer private-t")
        if request.method == "POST":
            endpoint = request.url.path.rsplit("/", 1)[-1]
            self.assertIn(endpoint, ("play", "previous", "next", "toggle", "stop"))
            self.assertEqual(str(request.url), songloft.API + "/player/" + endpoint)
            self.writes.append((endpoint, json.loads(request.content)))
            if self.write_timeout:
                raise httpx.ReadTimeout("private-t")
            return httpx.Response(200, json={"success": True, "data": {"private": "private-t"}})
        self.assertEqual(request.method, "GET")
        self.assertEqual(str(request.url.copy_with(query=None)), songloft.API + "/player/status")
        self.assertEqual(dict(request.url.params), {"account_id": "private-a", "device_id": "private-d"})
        return httpx.Response(200, json={"success": True, "data": {
            "state": self.state, "volume": 51, "position": 25.3, "duration": 100,
            "playlist_id": 4, "play_mode": "random", "account_id": "private-a", "device_id": "private-d",
            "current_song": {"id": 1, "title": "春风1", "artist": "歌手甲", "cover_url": "http://private"}}})

    async def test_status_and_search_do_not_log_voice_turns_or_export_ids(self):
        with patch.object(songloft, "binding", return_value=BINDING), redirect_stdout(StringIO()) as log:
            response = await self.http.get(STATUS)
            library = await self.http.post(LIBRARY, json=QUERY)
        self.assertNotIn("ROUTER_TIMING", log.getvalue())
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["available"])
        self.assertEqual(data["playlists"], [{"name": "Music", "count": 21}, {"name": "收藏", "count": 0}])
        self.assertEqual((data["state"], data["volume"], data["position"], data["duration"],
                          data["playlist"], data["mode"]), ("playing", 51, 25, 100, "Music", "random"))
        self.assertEqual(data["song"], {"title": "春风1", "artist": "歌手甲"})
        self.assertRegex(data["revision"], r"^[0-9a-f]{32}$")
        self.assertIn("pause", data["actions"])
        self.assertNotIn("play", data["actions"])
        first = library.json()["items"][0]
        self.assertRegex(first.pop("selection"), r"^[0-9a-f]{64}$")
        self.assertEqual(first, data["song"])
        self.assertNotRegex(response.text + library.text, "private|account_id|device_id|playlist_id|token|http:")

    async def test_player_timeout_preserves_library(self):
        with patch.object(songloft, "binding", return_value=BINDING), \
                patch.object(songloft, "api", side_effect=httpx.ReadTimeout("private-t")) as api:
            response = await self.http.get(STATUS)
            data = response.json()
            self.assertFalse(data["available"])
            self.assertNotIn("private-t", response.text)
            self.assertEqual(data["playlists"][0]["count"], 21)
            self.assertEqual((await self.http.post(LIBRARY, json=QUERY)).json()["total"], 21)
            api.assert_awaited_once()

    async def test_unbound_search_partial_matches_and_pagination(self):
        status = (await self.http.get(STATUS)).json()
        self.assertFalse(status["available"])
        self.assertEqual(status["playlists"][0]["count"], 21)
        with patch.object(songloft, "binding", side_effect=AssertionError):
            for query in ("春", " 手甲 "):
                first = (await self.http.post(LIBRARY, json={**QUERY, "query": query})).json()
                self.assertEqual((first["page"], first["total"], len(first["items"])), (1, 21, 20))
                last = (await self.http.post(LIBRARY, json={**QUERY, "query": query, "page": 2})).json()
                self.assertRegex(last["items"][0].pop("selection"), r"^[0-9a-f]{64}$")
                self.assertEqual(last["items"], [{"title": "春风21", "artist": "歌手甲"}])
            for body in ({**QUERY, "playlist": "收藏"}, {**QUERY, "query": "不存在"}):
                data = (await self.http.post(LIBRARY, json=body)).json()
                self.assertEqual((data["total"], data["items"]), (0, []))
        self.assertFalse(self.calls)

    async def test_reject_duplicate_and_mixed_playlists(self):
        self.db.executescript("""
            INSERT INTO playlists VALUES(7,'Music','normal');
            INSERT INTO songs VALUES(30,'不应展示','歌手乙','remote',0);
            INSERT INTO playlist_songs VALUES(31,1,1,1),(32,1,30,2);
        """)
        status = (await self.http.get(STATUS)).json()
        self.assertEqual([row["count"] for row in status["playlists"]], [None, None])
        for name in ("Music", "收藏"):
            response = await self.http.post(LIBRARY, json={**QUERY, "playlist": name})
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("不应展示", response.text)

    async def test_disabled_without_absolute_path_never_touches_the_player(self):
        self.authorize()
        for path in (None, Path("relative.db")):
            with patch.object(songloft, "DB", path), patch.object(songloft, "binding", side_effect=AssertionError):
                data = (await self.http.get(STATUS)).json()
                self.assertFalse(data["available"])
                self.assertNotIn("revision", data)
                self.assertEqual((await self.http.post(LIBRARY, json=QUERY)).status_code, 503)
        self.assertFalse(self.calls)

    async def test_internal_only(self):
        other = await self.client("192.0.2.5")
        for method, url, body in (("GET", STATUS, None), ("POST", LIBRARY, QUERY),
                                  ("POST", ACTION, {"action": "next", "revision": "a" * 32})):
            response = await other.request(method, url, json=body, headers={"X-Forwarded-For": "127.0.0.1"})
            self.assertEqual(response.status_code, 403)
            for headers, code in (({"Authorization": "Bearer wrong"}, 401), ({"Origin": "null"}, 403),
                                  ({"X-Forwarded-For": "127.0.0.1"}, 403)):
                response = await self.http.request(method, url, json=body, headers=headers)
                self.assertEqual(response.status_code, code)
            self.assertEqual((await self.http.request(method, url + "?q=x", json=body)).status_code, 403)
        self.assertEqual((await self.http.request("GET", STATUS, content=b"x")).status_code, 413)
        self.assertEqual((await self.http.post("/v1/music/play", json={})).status_code, 404)
        self.assertEqual((await other.get(STATUS)).status_code, 403)

    async def test_private_bind_only_accepts_direct_local_connection(self):
        host = "192.168.1.10"
        with patch.dict(os.environ, HOME_VOICE_ROUTER_BIND=host):
            local = await self.client(host)
            remote = await self.client("192.168.1.58")
            url = f"http://{host}:8770{STATUS}"
            self.assertEqual((await local.get(url)).status_code, 200)
            self.assertEqual((await remote.get(url)).status_code, 403)
            self.assertEqual((await local.get(STATUS)).status_code, 403)
            self.assertEqual((await local.get(url, headers={"Forwarded": "for=127.0.0.1"})).status_code, 403)

    async def test_library_schema_and_size(self):
        for body in ({}, [], {**QUERY, "playlist": "其他"}, {**QUERY, "query": "x" * 81},
                     {**QUERY, "query": None}, {**QUERY, "page": False}, {**QUERY, "page": 0},
                     {**QUERY, "device_id": "D"}, {**QUERY, "action": "next"}):
            self.assertEqual((await self.http.post(LIBRARY, json=body)).status_code, 400, body)
        self.assertEqual((await self.http.post(LIBRARY, content="{}")).status_code, 415)
        self.assertEqual((await self.http.post(LIBRARY, content=b"x" * 4097)).status_code, 413)
        self.assertFalse(self.calls)

    def authorize(self):
        speaker = next(e for e in discovery.catalog().values() if e.domain == "media_player")
        songloft.BINDING.write_text(json.dumps({**BINDING, "speaker": speaker.ident()}))
        songloft.BINDING.chmod(0o600)
        return speaker.owner

    async def command(self, action, **extra):
        status = (await self.http.get(STATUS)).json()
        self.assertIn(action, status["actions"])
        return {"action": action, "revision": status["revision"], **extra}

    async def submit(self, body, outcome):
        response = await self.http.post(ACTION, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"outcome": outcome})

    async def test_controls_recheck_and_consume_revision_once(self):
        self.authorize()
        for action, endpoint in (("pause", "toggle"), ("play", "toggle"),
                                 ("previous", "previous"), ("next", "next")):
            with self.subTest(action=action):
                self.state = "paused" if action == "play" else "playing"
                body = await self.command(action)
                await self.submit(body, "sent")
                await self.submit(body, "stale")
                self.assertEqual(self.writes, [(endpoint, {"account_id": "private-a", "device_id": "private-d"})])
                self.writes.clear()

    async def test_track_selection_and_removal(self):
        self.authorize()
        rows = (await self.http.post(LIBRARY, json=QUERY)).json()["items"]
        self.assertNotEqual(rows[0]["selection"], rows[1]["selection"])
        body = await self.command("track", playlist="Music", selection=rows[1]["selection"])
        await self.submit(body, "sent")
        self.assertEqual(self.writes, [("play", {"account_id": "private-a", "device_id": "private-d",
                                                 "playlist_id": 4, "song_id": 2, "play_mode": "order"})])
        body = await self.command("track", playlist="Music", selection=rows[2]["selection"])
        self.db.execute("DELETE FROM playlist_songs WHERE song_id=3")
        self.db.commit()
        await self.submit(body, "stale")
        self.assertEqual(len(self.writes), 1)

    async def test_random_uses_whole_selected_playlist_and_shuffle_mode(self):
        self.authorize()
        self.db.execute("INSERT INTO playlist_songs VALUES(40,1,3,1)")
        self.db.commit()
        self.state = "idle"
        for playlist, ident, last in (("Music", 4, 21), ("收藏", 1, 3)):
            body = await self.command("random", playlist=playlist)
            with patch.object(songloft.secrets, "choice", side_effect=lambda rows: rows[-1]) as choose:
                await self.submit(body, "sent")
                await self.submit(body, "stale")
                choose.assert_called_once()
            self.assertEqual(self.writes, [("play", {"account_id": "private-a", "device_id": "private-d",
                                                     "playlist_id": ident, "song_id": last, "play_mode": "random"})])
            self.writes.clear()

    async def test_random_never_falls_back_to_another_playlist(self):
        self.authorize()
        await self.submit(await self.command("random", playlist="收藏"), "stale")
        body = await self.command("random", playlist="Music")
        self.db.executescript("UPDATE playlists SET id=6 WHERE id=4; UPDATE playlist_songs SET playlist_id=6")
        await self.submit(body, "stale")
        body = await self.command("random", playlist="Music")
        self.db.executescript("UPDATE songs SET type='remote' WHERE id=21")
        await self.submit(body, "blocked")
        self.assertFalse(self.writes)

    async def test_random_rechecks_lock_permission_and_write_timeout(self):
        owner = self.authorize()
        body = await self.command("random", playlist="Music")
        async with self.app.state.router.device_lock.hold([owner]), asyncio.timeout(2):
            await self.submit(body, "busy")
        body = await self.command("random", playlist="Music")
        with patch.dict(PERMISSIONS, {"read_only_devices": ["智能音箱"]}):
            await self.submit(body, "blocked")
        self.assertFalse(self.writes)
        self.write_timeout = True
        body = await self.command("random", playlist="Music")
        old = await self.command("next")
        await self.submit(body, "unconfirmed")
        await self.submit(body, "stale")
        await self.submit(old, "stale")
        self.assertEqual(len(self.writes), 1)

    async def test_timeout_does_not_repeat_write(self):
        self.authorize()
        self.write_timeout = True
        body = await self.command("next")
        await self.submit(body, "unconfirmed")
        await self.submit(body, "stale")
        self.assertEqual([name for name, _ in self.writes], ["next"])

    async def test_state_and_permission_changes_prevent_writes(self):
        self.authorize()
        body = await self.command("pause")
        self.state = "paused"
        await self.submit(body, "stale")
        body = await self.command("play")
        with patch.dict(PERMISSIONS, {"read_only_devices": ["智能音箱"]}):
            await self.submit(body, "blocked")
            self.assertFalse((await self.http.get(STATUS)).json().get("actions"))
        self.assertFalse(self.writes)

    async def test_busy_speaker_does_not_queue_action(self):
        owner = self.authorize()
        body = await self.command("next")
        async with self.app.state.router.device_lock.hold([owner]), asyncio.timeout(2):
            await self.submit(body, "busy")
        self.assertFalse(self.writes)

    async def test_action_schema_and_size(self):
        control = {"action": "next", "revision": "a" * 32}
        track = {**control, "action": "track", "playlist": "Music", "selection": "b" * 64}
        random = {**control, "action": "random", "playlist": "Music"}
        for body in ({}, [], {"action": "pause"}, {**control, "action": "toggle"}, {**control, "action": "stop"},
                     {**control, "action": "random"}, {**random, "playlist": "其他"},
                     {**random, "selection": "a" * 64}, {**random, "song_id": 1}, {**random, "query": "春"},
                     {**control, "revision": "A" * 32}, {**control, "revision": None},
                     {**control, "device_id": "D"}, {**control, "action": "track"},
                     {**track, "action": "play"}, {**track, "playlist": "其他"},
                     {**track, "song_id": 3}, {**track, "selection": "x" * 64}):
            self.assertEqual((await self.http.post(ACTION, json=body)).status_code, 400, body)
        self.assertEqual((await self.http.post(ACTION, content="{}")).status_code, 415)
        self.assertEqual((await self.http.post(ACTION, content=b"x" * 4097)).status_code, 413)
        self.assertFalse(self.calls)

    async def test_two_clients_and_voice_cannot_reuse_the_old_queue(self):
        self.authorize()
        first, second = await self.command("next"), await self.command("next")
        replies = await asyncio.gather(self.http.post(ACTION, json=first), self.http.post(ACTION, json=second))
        outcomes = [r.json()["outcome"] for r in replies]
        self.assertEqual(outcomes.count("sent"), 1)
        self.assertTrue(set(outcomes) <= {"sent", "busy", "stale"})
        body = await self.command("next")
        await self.app.state.router.turn({"messages": [{"role": "user", "content": "上一首"}]})
        self.assertEqual(len(self.writes), 1)
        await self.app.state.router.turn({"messages": [{"role": "user", "content": DIALOGUE["confirm"]}]})
        await self.submit(body, "stale")
        self.assertEqual([name for name, _ in self.writes], ["next", "previous"])

    @patch.dict(DIALOGUE, confirm_writes=False)
    async def test_voice_stop_invalidates_web_controls_even_on_timeout(self):
        self.authorize()
        for timeout in (False, True):
            self.write_timeout = timeout
            old = await self.command("pause")
            self.writes.clear()
            response = await self.http.post("/v1/chat/completions", json={
                "messages": [{"role": "user", "content": "停止播放"}]})
            self.assertIn("未确认" if timeout else "已发送停止播放", response.json()["choices"][0]["message"]["content"])
            await self.submit(old, "stale")
            self.assertEqual(self.writes, [("stop", {"account_id": "private-a", "device_id": "private-d"})])

    async def test_expired_confirmation_and_rebinding(self):
        self.authorize()
        with patch("agent.music.REVISION_TTL", -1):
            body = await self.command("next")
        await self.submit(body, "stale")
        body = await self.command("pause")
        cfg = json.loads(songloft.BINDING.read_text())
        songloft.BINDING.write_text(json.dumps({**cfg, "speaker": "different"}))
        await self.submit(body, "blocked")
        self.assertFalse(self.writes)

    async def test_idle_only_starts_local_playback(self):
        self.authorize()
        self.state = "idle"
        status = (await self.http.get(STATUS)).json()
        self.assertEqual(status["actions"], ["track", "random"])
        await self.submit({"action": "next", "revision": status["revision"]}, "blocked")
        selection = (await self.http.post(LIBRARY, json=QUERY)).json()["items"][0]["selection"]
        await self.submit(await self.command("track", playlist="Music", selection=selection), "sent")
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.writes[0][1]["song_id"], 1)

    async def test_queue_change_without_pause_invalidates_skip(self):
        self.authorize()
        body = await self.command("previous")
        with patch.object(songloft, "api", return_value={"state": "playing", "playlist_id": 4,
                          "current_song": {"id": 7}, "play_mode": "random"}) as api:
            await self.submit(body, "stale")
            api.assert_awaited_once()
            self.assertEqual(api.await_args.args[1], "/player/status")
        self.assertFalse(self.writes)
