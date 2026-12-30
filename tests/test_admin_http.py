"""后台经由 ASGI 在内存中发请求，数据在临时目录，系统服务一律模拟。"""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import re
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx

import admin
from admin_data import AdminData
from configuration import DIALOGUE, IDS, Invalid
from tests.fixtures import Fixtures


BASE = f"http://{admin.HOST}:{admin.PORT}"
SESSION = "x-xiaoai-session"
SERVICES = [{"key": "router", "online": True, "port": 8770, "pid": 123},
            {"key": "asr", "online": None, "port": 8769, "pid": None}]
METRICS = {"router": [{"route": "local", "ms": 27}], "asr": [], "jobs": []}


class AdminHTTPTests(Fixtures, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = AdminData(root / "tasks.db", root / "preferences.db")
        self.enterContext(patch.dict(DIALOGUE, {"local_memory": True}))
        self.enterContext(patch("subprocess.run", side_effect=AssertionError("禁止真实服务操作")))
        self.enterContext(patch("httpx.AsyncHTTPTransport.handle_async_request",
                                side_effect=AssertionError("禁止真实网络")))
        self.music = self.enterContext(patch.object(admin.admin_music, "status", return_value={"available": False}))
        self.search = self.enterContext(patch.object(admin.admin_music, "search", return_value={"items": []}))
        self.execute = self.enterContext(patch("tools.control.run", side_effect=AssertionError("禁止设备操作")))
        self.owner = self.enterContext(patch.object(admin, "owner_connection", return_value=True))
        self.services = self.enterContext(patch.object(admin.admin_metrics, "services", return_value=SERVICES))
        self.metrics = self.enterContext(patch.object(admin.admin_metrics, "metrics", return_value=METRICS))
        self.restart = self.enterContext(patch.object(admin.admin_settings, "restart", return_value={"model": "demo"}))
        self.apply = self.enterContext(patch.object(admin.admin_settings, "apply", return_value={"ok": True}))
        self.snapshot = self.enterContext(patch.object(admin.admin_settings, "snapshot", return_value={"model": "demo", "values":{"local_memory":True}}))
        (root / "index.html").write_text('<meta name="session" content="@SESSION@">')
        self.enterContext(patch.object(admin, "STATIC", root))
        self.app = admin.make_app(data=self.data)
        transport = httpx.ASGITransport(app=self.app, client=("127.0.0.1", 49321))
        self.http = await self.enterAsyncContext(httpx.AsyncClient(transport=transport, base_url=BASE))
        self.headers = {SESSION: await self.session(), "Origin": BASE}

    async def session(self):
        response = await self.http.get("/")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertNotIn("@SESSION@", response.text)
        return re.search(r'<meta name="session" content="([^"]+)">', response.text)[1]

    async def api(self, path, payload=None, expected=200):
        if payload is None:
            response = await self.http.get("/api/" + path, headers=self.headers)
        else:
            response = await self.http.post("/api/" + path, json=payload, headers=self.headers)
        self.assertEqual(response.status_code, expected, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["x-frame-options"], "DENY")
        return response.json()

    async def test_session_requires_same_user_and_expires(self):
        self.owner.assert_called_once_with(49321)
        self.owner.return_value = False
        denied = await self.http.get("/")
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn(self.headers[SESSION], denied.text)
        for headers in ({}, {SESSION: "invalid"}):
            response = await self.http.get("/api/overview", headers=headers)
            self.assertEqual(response.status_code, 401)
        with patch.object(admin, "time", wraps=time) as clock:
            clock.monotonic.return_value = time.monotonic() + 9 * 3600
            await self.api("overview", expected=401)
        self.services.assert_not_called()

    async def test_external_disable_closes_live_admin_access(self):
        self.snapshot.return_value = {"values":{"local_memory":False}}
        await self.api("memory", expected=400)
        await self.api("memory/save", {"slot":"drink","value":"茶","revision":""}, expected=400)
        self.assertFalse(self.data.memory_path.exists())

    async def test_scope_host_origin_and_csrf(self):
        transport = httpx.ASGITransport(app=self.app, client=("192.0.2.19", 49000))
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as remote:
            self.assertEqual((await remote.get("/", headers=self.headers)).status_code, 403)
            self.assertEqual((await remote.get("/api/overview", headers=self.headers)).status_code, 403)
        for header in ({"Host": "other.invalid"}, {"Origin": "https://other.invalid"},
                       {"Sec-Fetch-Site": "cross-site"}, {"Content-Type": "text/plain"}, {"Origin": "null"}):
            with self.subTest(header=header):
                response = await self.http.post("/api/restart", json={"target": "router"},
                                                headers={**self.headers, **header})
                self.assertEqual(response.status_code, 403)
        for headers, status in (({SESSION: self.headers[SESSION]}, 403), ({"Origin": BASE}, 401)):
            response = await self.http.post("/api/restart", json={"target": "router"}, headers=headers)
            self.assertEqual(response.status_code, status)
        await self.api("overview?debug=1", expected=403)
        self.assertEqual((await self.http.delete("/api/tasks", headers=self.headers)).status_code, 403)
        self.restart.assert_not_called()

    async def test_body_schema_and_allowlist(self):
        for payload, extra, status in ((b" " * 4097, {}, 413), (b"{}", {"Transfer-Encoding": "chunked"}, 413),
                                       (b"{", {}, 400), (b"[]", {}, 400)):
            response = await self.http.post("/api/restart", content=payload,
                headers={**self.headers, "Content-Type": "application/json", **extra})
            self.assertEqual(response.status_code, status)
        await self.api("restart", {"target": "router", "extra": "other"}, 400)
        await self.api("restart", {"target": "asr"}, 400)
        await self.api("settings", {"token": "x"}, 400)
        await self.api("devices", {"op": "on"}, 404)
        await self.api("memory/clear", {}, 404)
        await self.api("unknown", expected=404)
        self.assertEqual((await self.http.get("/assets/settings.py")).status_code, 404)
        self.restart.assert_not_called()
        self.apply.assert_not_called()
        self.execute.assert_not_called()

    async def test_read_only_music_and_search(self):
        self.assertEqual(await self.api("music"), {"available": False})
        self.music.assert_called_once_with()
        # 即使播放状态不可用，仍可独立查询两个本地歌单。
        self.assertEqual(await self.api("music/search", {"playlist": "收藏", "query": ""}), {"items": []})
        self.search.assert_called_once_with("收藏", "", 1)
        await self.api("music/search", {"playlist": "Music", "query": "春风", "page": 2})
        self.search.assert_called_with("Music", "春风", 2)
        self.execute.assert_not_called()

    async def test_music_rejects_invalid_requests_before_reading(self):
        body = {"playlist": "Music", "query": ""}
        self.assertEqual((await self.http.get("/api/music")).status_code, 401)
        await self.api("music?q=1", expected=403)
        await self.api("music/search?q=1", body, 403)
        for changes, status in (({SESSION: "expired"}, 401), ({"Origin": "https://other.invalid"}, 403),
                                ({"Sec-Fetch-Site": "cross-site"}, 403), ({"Content-Type": "text/plain"}, 403)):
            response = await self.http.post("/api/music/search", json=body, headers={**self.headers, **changes})
            self.assertEqual(response.status_code, status)
        await self.api("music/search", {**body, "query": "x" * 4097}, 413)
        for invalid in ({"playlist": "Music"}, {**body, "playlist": "其他"}, {**body, "query": None},
                        {**body, "query": "歌" * 81}, {**body, "device_id": "x"}, {**body, "page": True},
                        {**body, "page": 0}, {**body, "page": "2"}, {**body, "page": 1, "action": "play"}):
            with self.subTest(body=invalid):
                await self.api("music/search", invalid, 400)
        for path in ("music", "music/play", "music/player/next"):
            await self.api(path, {"action": "play"}, 404)
        self.music.assert_not_called()
        self.search.assert_not_called()
        self.execute.assert_not_called()

    async def test_music_action_forwards_only_explicit_commands_once(self):
        revision = "abcd1234" * 4
        commands = [{"action": op, "revision": revision} for op in ("play", "pause", "previous", "next")]
        commands.extend({"action": "random", "revision": revision, "playlist": name}
                        for name in ("Music", "收藏"))
        commands.extend({"action": "track", "revision": revision, "playlist": name, "selection": "01ef" * 16}
                        for name in ("Music", "收藏"))
        with patch.object(admin.admin_music, "action", return_value={"outcome": "sent"}) as send:
            for command in commands:
                with self.subTest(command=command):
                    send.reset_mock()
                    self.assertEqual(await self.api("music/action", command), {"outcome": "sent"})
                    send.assert_called_once_with(command)
        self.execute.assert_not_called()

    async def test_music_action_rejects_invalid_requests_before_dispatch(self):
        control = {"action": "play", "revision": "a" * 32}
        track = {**control, "action": "track", "playlist": "Music", "selection": "b" * 64}
        with patch.object(admin.admin_music, "action", return_value={"outcome": "sent"}) as send:
            await self.api("music/action?op=play", control, 403)
            for headers, status in (({"Origin": BASE}, 401), ({SESSION: self.headers[SESSION]}, 403),
                                    ({**self.headers, "Origin": "https://other.invalid"}, 403),
                                    ({**self.headers, "Content-Type": "text/plain"}, 403)):
                response = await self.http.post("/api/music/action", json=control, headers=headers)
                self.assertEqual(response.status_code, status)
            for invalid in ({"action": "play"}, {**control, "action": "toggle"}, {**control, "action": []},
                            {**control, "revision": None}, {**control, "revision": "a" * 31},
                            {**control, "revision": "A" * 32}, {**control, "device_id": "x"},
                            {**control, "action": "track"}, {**track, "action": "play"},
                            {**control, "action": "random"}, {**track, "action": "random"},
                            {**control, "action": "random", "playlist": "其他"},
                            {**track, "playlist": "其他"}, {**track, "selection": "b" * 63},
                            {**track, "selection": "Z" * 64}, {**track, "selection": None},
                            {**track, "song_id": 1}):
                with self.subTest(body=invalid):
                    await self.api("music/action", invalid, 400)
            send.assert_not_called()
        self.execute.assert_not_called()

    async def test_overview_and_device_privacy(self):
        self.data.save("name", "测试称呼", "")
        overview = await self.api("overview")
        self.assertEqual(overview["services"], SERVICES)
        self.assertEqual(overview["metrics"], METRICS)
        self.assertEqual(overview["tasks"], 0)
        self.assertGreater(overview["devices"], 0)
        groups = await self.api("devices")
        self.assertEqual(overview["entities"], sum(len(g["items"]) for g in groups))
        self.assertIn("空调", [g["name"] for g in groups])
        for group in groups:
            self.assertEqual(set(group), {"name", "items"})
            for item in group["items"]:
                self.assertEqual(set(item), {"domain", "name", "ops"})
        logs = await self.api("logs")
        self.assertEqual(logs, METRICS)
        for marker in (*IDS.values(), "测试称呼", self.headers[SESSION], "entity_id", "unique_id", "media_player.test"):
            self.assertNotIn(marker, str((overview, groups, logs)))

    async def test_unavailable_sources_and_redaction(self):
        with patch.object(admin.discovery, "catalog", side_effect=Invalid("设备暂不可用")), \
                patch.object(self.data, "tasks", side_effect=sqlite3.Error("private/path")):
            summary = await self.api("overview")
            self.assertEqual(summary["services"], SERVICES)
            self.assertIsNone(summary["devices"])
            self.assertIsNone(summary["entities"])
            self.assertIsNone(summary["tasks"])
            await self.api("devices", expected=400)
        self.metrics.side_effect = OSError("private/path")
        with redirect_stdout(StringIO()) as captured:
            failure = await self.api("logs", expected=503)
        self.assertNotIn("private/path", str(failure) + captured.getvalue())

    async def test_offline_preview_never_applies(self):
        for text, previous, marker in [("开灯", "", "预览"), ("再降一度", "打开空调", "相对调节"),
                                       ("每天八点打开空调", "", "定时任务"), ("记住我叫小明", "", "记忆预览")]:
            output = await self.api("preview", {"text": text, "previous": previous})
            self.assertIn(marker, output["answer"])
            self.assertNotIn("小明", output["answer"])
        for text in ("  ", "最近对话历史：", 123, "开灯\n关灯", "灯" * 181):
            await self.api("preview", {"text": text, "previous": ""}, 400)
        self.assertFalse(self.data.tasks_path.exists())
        self.assertFalse(self.data.memory_path.exists())
        self.execute.assert_not_called()

    async def test_schedule_create_and_cancel(self):
        await self.api("tasks/preview", {"text": "现在开灯"}, 400)
        text = "十分钟后开灯"
        preview = await self.api("tasks/preview", {"text": text})
        self.assertEqual(await self.api("tasks"), [])
        await self.api("tasks/create", {"text": "十分钟后开空调", "revision": preview["revision"]}, 400)
        inserted = await self.api("tasks/create", {"text": text, "revision": preview["revision"]})
        self.assertTrue(inserted["created"])
        row = inserted["task"]
        self.assertEqual(await self.api("tasks"), [row])
        await self.api("tasks/cancel", {"id": row["id"], "due": row["due"] + 1}, 400)
        await self.api("tasks/cancel", {"id": row["id"], "due": row["due"]})
        self.assertFalse(await self.api("tasks"))
        self.execute.assert_not_called()

    async def test_memory_and_settings(self):
        payload = {"slot": "temperature", "value": "26", "revision": ""}
        await self.api("memory/save", {**payload, "value": "100"}, 400)
        await self.api("memory/save", payload)
        await self.api("memory/save", {**payload, "value": "25"}, 400)
        item, = await self.api("memory")
        self.assertEqual(item["value"], "26度")
        await self.api("memory/forget", {"slot": item["slot"], "revision": item["revision"]})
        self.assertEqual(await self.api("memory"), [])
        self.assertEqual(await self.api("settings"), {"model": "demo", "values": {"local_memory": True}})
        await self.api("settings", {"values": {}, "revision": "r"})
        self.apply.assert_called_once_with(values={}, revision="r")
        await self.api("restart", {"target": "router"})
        self.restart.assert_called_once_with()
        self.execute.assert_not_called()
