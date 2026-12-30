"""Only authenticated users may read or change the local voice history."""
import asyncio
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, PropertyMock, patch

import httpx

import admin
from admin_mobile import Mobile
from tests.test_admin_mobile_http import CLIENT, LAN, configured


BASE = f"http://{admin.HOST}:{admin.PORT}"
SESSION = "x-xiaoai-session"
URL = "/api/history"
TRANSCRIPT = "识别到的测试原文"
ANSWER = "测试回复"
SNAPSHOT = {"enabled": True, "records": [{"id": 9, "text": TRANSCRIPT, "answer": ANSWER}]}


class HistoryHTTP(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(configured())
        self.mobile = Mobile(root / "mobile")
        self.enterContext(patch.object(Mobile, "online", new_callable=PropertyMock, return_value=True))
        self.enterContext(patch.object(admin, "owner_connection", return_value=True))
        for target in ("admin_settings.restart", "tools.control.run", "subprocess.run",
                       "httpx.AsyncHTTPTransport.handle_async_request", "httpx.HTTPTransport.handle_request"):
            blocked = self.enterContext(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(blocked.assert_not_called)
        self.enterContext(patch("admin_metrics.services", return_value=[]))
        self.enterContext(patch("admin_metrics.metrics", return_value={"router": [], "asr": [], "jobs": []}))
        self.enterContext(patch("admin_asr.snapshot", return_value={"provider": "local"}))
        self.enterContext(patch("admin.discovery.catalog", return_value={}))
        self.history = Mock(spec=admin.History)
        self.history.snapshot.return_value = SNAPSHOT
        data = Mock(spec=admin.AdminData)
        data.tasks.return_value = []
        self.app = admin.make_app(data, mobile=self.mobile, history=self.history)
        self.mac = await self.client(BASE, admin.HOST)
        self.phone = await self.client(LAN, CLIENT)
        await self.token(self.mac)

    async def client(self, origin, ip):
        transport = httpx.ASGITransport(app=self.app, client=(ip, 49155))
        return await self.enterAsyncContext(httpx.AsyncClient(
            transport=transport, base_url=origin, headers={"Origin": origin}, trust_env=False))

    async def token(self, client):
        page = await client.get("/")
        self.assertEqual(page.status_code, 200)
        client.headers[SESSION] = re.search(r'<meta name="session" content="([^"]+)">', page.text)[1]

    async def pair(self):
        result = await self.mac.post("/api/mobile/code", json={})
        paired = await self.phone.post("/pair", json={"code": result.json()["code"]})
        self.assertEqual(paired.status_code, 200)
        self.assertEqual((await self.phone.get(URL)).status_code, 401)
        await self.token(self.phone)

    async def test_owner_and_paired_phone_can_read_toggle_remove_clear_without_caching(self):
        await self.pair()
        for client in (self.mac, self.phone):
            result = await client.get(URL)
            self.assertEqual(result.json(), SNAPSHOT)
            self.assertEqual(result.headers["cache-control"], "no-store")
            self.history.snapshot.assert_called_once_with()
            for action, body in (("toggle", {"enabled": False}), ("toggle", {"enabled": True}),
                                 ("remove", {"id": 9}), ("clear", {})):
                self.history.reset_mock()
                response = await client.post(URL + "/" + action, json=body)
                self.assertEqual(response.json(), {"ok": True})
                self.assertEqual(response.headers["cache-control"], "no-store")
                getattr(self.history, action).assert_called_once_with(*body.values())
            self.history.reset_mock()

    async def test_unpaired_missing_session_or_revoked_phone_cannot_read_or_write(self):
        self.assertIn("history.js", admin.FILES)
        self.assertNotIn("history.js", admin.PUBLIC)
        self.assertEqual((await self.phone.get("/assets/history.js")).status_code, 401)
        stranger = await self.client(BASE, admin.HOST)
        for client in (stranger, self.phone):
            self.assertEqual((await client.get(URL)).status_code, 401)
            self.assertEqual((await client.post(URL + "/clear", json={})).status_code, 401)
        await self.pair()
        self.mobile.revoke()
        self.assertEqual((await self.phone.get(URL)).status_code, 401)
        self.assertEqual((await self.phone.post(URL + "/toggle", json={"enabled": True})).status_code, 401)
        self.assertEqual(self.history.method_calls, [])

    async def test_invalid_fields_and_cross_site_requests_cannot_mutate(self):
        for value in (True, False, 0, -1, 2**63, 1.1, "1", None, [], {}):
            result = await self.mac.post(URL + "/remove", json={"id": value})
            self.assertEqual(result.status_code, 400)
        for value in (1, 0, "yes", None, [], {}):
            result = await self.mac.post(URL + "/toggle", json={"enabled": value})
            self.assertEqual(result.status_code, 400)
        for action, body in (("clear", {"all": True}), ("remove", {}), ("toggle", {"enabled": True, "id": 2})):
            self.assertEqual((await self.mac.post(URL + "/" + action, json=body)).status_code, 400)
        for header in ({"Origin": "https://other.example"}, {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual((await self.mac.get(URL, headers=header)).status_code, 403)
            self.assertEqual((await self.mac.post(URL + "/clear", json={}, headers=header)).status_code, 403)
        self.assertEqual(self.history.method_calls, [])

    async def test_revoke_during_read_discards_result(self):
        await self.pair()
        started, release = Event(), Event()

        def slow_read():
            started.set()
            release.wait(3)
            return SNAPSHOT

        self.history.snapshot.side_effect = slow_read
        task = asyncio.create_task(self.phone.get(URL))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            self.mobile.revoke()
        finally:
            release.set()
            response = await task
        self.assertEqual(response.status_code, 401)
        self.assertNotIn(TRANSCRIPT, response.text)
        self.assertNotIn(ANSWER, response.text)

    async def test_store_errors_never_disclose_private_text(self):
        self.history.snapshot.side_effect = sqlite3.OperationalError(TRANSCRIPT)
        self.history.clear.side_effect = OSError(ANSWER)
        self.history.remove.side_effect = admin.Invalid(TRANSCRIPT)
        with redirect_stdout(StringIO()) as output:
            for result in (await self.mac.get(URL), await self.mac.post(URL + "/clear", json={}),
                           await self.mac.post(URL + "/remove", json={"id": 1})):
                self.assertEqual(result.status_code, 503)
                self.assertNotIn(TRANSCRIPT, result.text)
                self.assertNotIn(ANSWER, result.text)
        self.assertNotIn(TRANSCRIPT, output.getvalue())
        self.assertNotIn(ANSWER, output.getvalue())

    async def test_dashboard_audio_metrics_and_logs_do_not_fetch_transcripts(self):
        for path in ("logs", "overview", "asr"):
            result = await self.mac.get("/api/" + path)
            self.assertEqual(result.status_code, 200)
            self.assertNotIn(TRANSCRIPT, result.text)
            self.assertNotIn(ANSWER, result.text)
        self.assertEqual(self.history.method_calls, [])
