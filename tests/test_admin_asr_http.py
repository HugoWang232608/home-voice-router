"""ASR console requests use in-memory clients, a temporary pairing store and a fake worker."""
import asyncio
from io import BytesIO
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, PropertyMock, patch
import wave

import httpx

import admin
from admin_mobile import Mobile
from tests.test_admin_mobile_http import CLIENT, LAN, configured


BASE = f"http://{admin.HOST}:{admin.PORT}"
SESSION = "x-xiaoai-session"
MODE = "x-xiaoai-audio"
URL = "/api/asr/test"
SETTINGS = dict(provider="deepseek", fallback=True, fallback_provider="local", revision="demo", consent=True)
RECORD = dict(ts=100, ms=110, audio_ms=1500, provider="local", status="200", fallback=False)
LOCAL = dict(provider="local", text="打开空调", ms=100, init_ms=1200)
ONLINE = dict(provider="deepseek", text="打开空调。", ms=300, init_ms=50)


def clip(samples=4000, rate=16000, silent=False):
    buf = BytesIO()
    with wave.open(buf, "wb") as f:
        f.setparams((1, 2, rate, 0, "NONE", ""))
        f.writeframes(bytes(2 * samples) if silent else (b"\x80\x00\x80\xff" * samples)[:samples*2])
    return buf.getvalue()


class ASRConsoleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(configured())
        self.mobile = Mobile(root / "mobile")
        self.enterContext(patch.object(Mobile, "online", new_callable=PropertyMock, return_value=True))
        self.enterContext(patch.object(admin, "owner_connection", return_value=True))
        self.enterContext(patch("admin_metrics.metrics", return_value={"asr": [RECORD], "router": ["private"]}))
        self.snapshot = self.enterContext(patch("admin_asr.snapshot", return_value={"provider": "local"}))
        self.apply = self.enterContext(patch("admin_asr.apply", return_value={"provider": "deepseek"}))
        self.run = self.enterContext(patch("admin_audio.subprocess.run", side_effect=self.worker))
        for target in ("tools.control.run", "admin.explain", "admin_settings.restart",
                       "httpx.AsyncHTTPTransport.handle_async_request", "httpx.HTTPTransport.handle_request"):
            blocked = self.enterContext(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(blocked.assert_not_called)
        data = Mock(spec=admin.AdminData)
        self.app = admin.make_app(data=data, mobile=self.mobile)
        self.addCleanup(lambda: self.assertEqual(data.method_calls, []))
        self.mac = await self.client(BASE, admin.HOST)
        self.phone = await self.client(LAN, CLIENT)
        await self.login(self.mac)

    def worker(self, cmd, **kwargs):
        self.assertEqual(Path(cmd[-2]).name, "compare.py")
        self.assertIn(cmd[-1], ("local", "both"))
        rows = [LOCAL, ONLINE] if cmd[-1] == "both" else [LOCAL]
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(rows).encode())

    async def client(self, origin, peer):
        transport = httpx.ASGITransport(app=self.app, client=(peer, 49151))
        return await self.enterAsyncContext(httpx.AsyncClient(
            transport=transport, base_url=origin, headers={"Origin": origin}, trust_env=False))

    async def login(self, client):
        if client is self.phone:
            code = (await self.mac.post("/api/mobile/code", json={})).json()["code"]
            self.assertEqual((await client.post("/pair", json={"code": code})).status_code, 200)
            self.assertEqual((await client.get("/api/asr")).status_code, 401)
        page = await client.get("/")
        client.headers[SESSION] = re.search(r'<meta name="session" content="([^"]+)">', page.text)[1]

    async def audio(self, client, raw=None, mode="local", **headers):
        hdr = {"Content-Type": "audio/wav", **headers}
        if mode is not None:
            hdr[MODE] = mode
        return await client.post(URL, headers=hdr, content=clip() if raw is None else raw)

    async def test_settings_and_stats_for_authenticated_mac_and_phone(self):
        await self.login(self.phone)
        for client in (self.mac, self.phone):
            response = await client.get("/api/asr")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-store")
            data = response.json()
            self.assertEqual(data["records"], [RECORD])
            self.assertEqual(data["provider"], "local")
            self.assertNotIn("private", response.text)
            result = await client.post("/api/asr", json=SETTINGS)
            self.assertEqual(result.json()["provider"], "deepseek")
            self.apply.assert_called_once_with(**SETTINGS)
            self.apply.reset_mock()
        self.run.assert_not_called()

    async def test_slow_fallback_optional_field_for_mac_and_phone(self):
        await self.login(self.phone)
        for client in (self.mac, self.phone):
            for enabled in (True, False):
                body = dict(SETTINGS, provider="local", fallback_provider="deepseek", slow_fallback=enabled)
                self.assertEqual((await client.post("/api/asr", json=body)).status_code, 200)
                self.apply.assert_called_once_with(**body)
                self.apply.reset_mock()
                for malformed in ({**body, "extra": True}, {k: v for k, v in body.items() if k != "consent"}):
                    self.assertEqual((await client.post("/api/asr", json=malformed)).status_code, 400)
                self.apply.assert_not_called()
        self.run.assert_not_called()

    async def test_no_session_or_revoked_mobile_cannot_change_read_or_upload(self):
        stranger = await self.client(BASE, admin.HOST)
        for client in (stranger, self.phone):
            self.assertEqual((await client.get("/api/asr")).status_code, 401)
            self.assertEqual((await client.post("/api/asr", json=SETTINGS)).status_code, 401)
            self.assertEqual((await self.audio(client, mode="deepseek-once")).status_code, 401)
        await self.login(self.phone)
        self.mobile.revoke()
        self.assertEqual((await self.audio(self.phone, mode="deepseek-once")).status_code, 401)
        self.snapshot.assert_not_called()
        self.apply.assert_not_called()
        self.run.assert_not_called()

    async def test_settings_reject_missing_consent_field_extra_options_and_non_json(self):
        for body in ({k: v for k, v in SETTINGS.items() if k != "consent"}, {**SETTINGS, "key": "private"}):
            self.assertEqual((await self.mac.post("/api/asr", json=body)).status_code, 400)
        self.assertEqual((await self.mac.post("/api/asr", json={"val": "x"*4097})).status_code, 413)
        self.assertEqual((await self.mac.post("/api/asr", content=clip(),
                                             headers={"Content-Type": "audio/wav"})).status_code, 403)
        self.apply.assert_not_called()

    async def test_online_consent_applies_once_and_does_not_change_routing(self):
        await self.login(self.phone)
        for client in (self.mac, self.phone):
            for mode, cmd, rows, samples in (("deepseek-once", "both", [LOCAL, ONLINE], 240000),
                                            ("local", "local", [LOCAL], 4000)):
                raw = clip(samples)
                result = await self.audio(client, raw, mode)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.headers["cache-control"], "no-store")
                self.assertEqual(result.json(), {"audio_ms": samples // 16, "results": rows})
                self.run.assert_called_once()
                self.assertEqual(self.run.call_args.args[0][-1], cmd)
                self.assertEqual(self.run.call_args.kwargs["input"], raw)
                self.run.reset_mock()
                self.assertEqual((await self.audio(client, mode=None)).status_code, 400)
                self.run.assert_not_called()
        self.apply.assert_not_called()

    async def test_reject_ambiguous_mode_type_origin_and_length(self):
        for mode in ("deepseek", "both", "yes", ""):
            self.assertEqual((await self.audio(self.mac, mode=mode)).status_code, 400)
        response = await self.mac.post(URL, content=clip(), headers=[
            ("Content-Type", "audio/wav"), (MODE, "local"), (MODE, "deepseek-once")])
        self.assertEqual(response.status_code, 400)
        self.assertEqual((await self.mac.post(URL, json={})).status_code, 403)
        for name, value, status in (("Origin", "https://wrong.example", 403), ("Content-Type", "audio/webm", 403),
                                    ("Sec-Fetch-Site", "cross-site", 403), ("Content-Length", "42", 400),
                                    ("Transfer-Encoding", "chunked", 413)):
            self.assertEqual((await self.audio(self.mac, **{name: value})).status_code, status)
        self.run.assert_not_called()

    async def test_invalid_audio_never_reaches_comparison_worker(self):
        for raw, status in ((clip(3999), 400), (clip(240001), 413), (clip(rate=8000), 400),
                            (clip(silent=True), 400), (b"bad!" + clip()[4:], 400),
                            (clip()[:-1], 400), (clip() + b"private-data", 400)):
            self.assertEqual((await self.audio(self.mac, raw, "deepseek-once")).status_code, status)
        self.run.assert_not_called()

    async def test_worker_timeout_and_unexpected_result_fail_closed(self):
        self.run.side_effect = [subprocess.TimeoutExpired("private", 50),
                                subprocess.CompletedProcess([], 0, stdout=json.dumps([ONLINE]))]
        for _ in range(2):
            result = await self.audio(self.mac)
            self.assertEqual(result.status_code, 400)
            self.assertNotIn("private", result.text)
            self.assertNotIn(ONLINE["text"], result.text)

    async def test_concurrent_test_is_refused_and_revoked_phone_gets_no_transcript(self):
        await self.login(self.phone)
        entered, release = Event(), Event()

        def hold(cmd, **kwargs):
            entered.set()
            release.wait(5)
            return self.worker(cmd, **kwargs)

        self.run.side_effect = hold
        task = asyncio.create_task(self.audio(self.phone))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            self.assertEqual((await self.audio(self.mac)).status_code, 429)
            self.mobile.revoke()
        finally:
            release.set()
            result = await task
        self.assertEqual(result.status_code, 401)
        self.assertNotIn(LOCAL["text"], result.text)
        self.run.assert_called_once()
