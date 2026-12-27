"""手机入口回归。通过内存 ASGI 客户端访问，未启动监听，数据只写临时目录。"""
from pathlib import Path
import re
import tempfile
import time
import unittest
from unittest.mock import PropertyMock, patch

import httpx

import admin
import admin_mobile as lan
from admin_data import AdminData
from admin_mobile import Mobile
from configuration import DIALOGUE, Invalid
from tests.fixtures import Fixtures


MAC = "http://127.0.0.1:8771"
LAN = "https://192.168.1.10:8772"
CLIENT = "192.168.1.58"
SESSION = "X-XiaoAI-Session"
TOKEN = re.compile(r'<meta name="session" content="([^"]+)">')


def configured():
    address = lan.parse_address("192.168.1.10/24")
    return patch.multiple(lan, ADDRESS=address, HOST=str(address.ip), NETWORK=address.network,
                          ORIGIN=LAN)


class MobileConfigTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.mobile = Mobile(root / "mobile")

    def test_cidr_must_be_a_private_host_with_usable_subnet(self):
        for value in ("", "127.0.0.1/24", "0.0.0.0/0", "203.0.113.1/24", "::/0", "192.168.1.1",
                      "192.168.1.0/24", "10.2.3.255/24", "10.1.2.3/7", "172.16.0.2/31"):
            self.assertIsNone(lan.parse_address(value), value)
        for value in ("192.168.1.10/24", "172.17.0.5/28", "10.0.0.1/20"):
            self.assertEqual(str(lan.parse_address(value)), value)

    async def test_enable_requires_both_cidr_and_local_opt_in(self):
        with patch.multiple(lan, ADDRESS=None, HOST=None, NETWORK=None, ORIGIN=""):
            self.assertFalse(self.mobile.status()["configured"])
            self.assertFalse(lan.permitted(CLIENT))
            with self.assertRaises(Invalid):
                await self.mobile.set_enabled(True)
        self.assertFalse(self.mobile.marker.exists())
        with configured(), patch.object(lan, "on_home_network", return_value=False):
            self.assertFalse(self.mobile.enabled)
            self.assertTrue((await self.mobile.set_enabled(True))["enabled"])
            self.assertFalse(self.mobile.online)
            with patch.object(lan, "NETWORK", lan.parse_address("192.168.1.10/20").network):
                self.assertFalse(self.mobile.enabled)
            self.assertFalse((await self.mobile.set_enabled(False))["enabled"])

    def test_interface_ip_mask_and_status_must_match(self):
        with configured(), patch("admin_mobile.subprocess.run") as run:
            with patch.object(lan.sys, "platform", "darwin"):
                run.return_value.stdout = ("en1: flags\n\tinet 192.168.1.10 netmask 0xffffff00\n"
                                           "\tstatus: inactive\nen2: flags\n\tstatus: active\n")
                self.assertFalse(lan.on_home_network())
                run.return_value.stdout = run.return_value.stdout.replace("inactive", "active")
                self.assertTrue(lan.on_home_network())
            with patch.object(lan.sys, "platform", "linux"):
                run.return_value.stdout = "2: eth0    inet 192.168.1.10/16 brd 192.168.255.255"
                self.assertFalse(lan.on_home_network())
                run.return_value.stdout = "2: eth0    inet 192.168.1.10/24 brd 192.168.1.255"
                self.assertTrue(lan.on_home_network())

    async def test_foreign_marker_or_link_never_overwritten(self):
        self.mobile.directory.mkdir(mode=0o700)
        self.mobile.marker.write_text("other")
        self.mobile.marker.chmod(0o600)
        with configured(), patch.object(lan, "on_home_network", side_effect=AssertionError):
            for enabled in (True, False):
                with self.assertRaises(Invalid):
                    await self.mobile.set_enabled(enabled)
                self.assertEqual(self.mobile.marker.read_text(), "other")
            target = self.mobile.directory.rename(self.mobile.directory.with_name("target"))
            self.mobile.directory.symlink_to(target, target_is_directory=True)
            with self.assertRaises(Invalid):
                await self.mobile.set_enabled(False)
            self.assertEqual(self.mobile.marker.read_text(), "other")


class MobileHTTPTests(Fixtures, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(configured())
        self.enterContext(patch("subprocess.run", side_effect=AssertionError("测试禁止真实系统调用")))
        self.enterContext(patch("admin_mobile.ensure_certificate", side_effect=AssertionError("禁止证书写入")))
        self.enterContext(patch("admin_mobile.on_home_network", return_value=False))
        self.enterContext(patch("httpx.AsyncHTTPTransport.handle_async_request",
                                side_effect=AssertionError("测试禁止真实网络")))
        self.execute = self.enterContext(patch("tools.control.run", side_effect=AssertionError("禁止设备操作")))
        self.enterContext(patch.object(admin, "owner_connection", return_value=True))
        self.enterContext(patch.dict(DIALOGUE, {"local_memory": True}))
        self.enterContext(patch.object(admin.admin_settings, "snapshot",
                                       return_value={"values": {"local_memory": True}}))
        self.enterContext(patch.object(admin.admin_settings, "restart", side_effect=AssertionError))
        self.enterContext(patch.object(admin.admin_settings, "apply", side_effect=AssertionError))
        self.data = AdminData(root / "tasks.db", root / "memory.db")
        self.mobile = Mobile(root / "mobile")
        self.enabled = self.enterContext(patch.object(Mobile, "enabled", new_callable=PropertyMock,
                                                      return_value=True))
        self.online = self.enterContext(patch.object(Mobile, "online", new_callable=PropertyMock,
                                                     return_value=True))
        self.app = admin.make_app(data=self.data, mobile=self.mobile)
        self.mac = await self.client("127.0.0.1", MAC)
        self.mac.headers[SESSION] = await self.token(self.mac)
        self.phone = await self.client()

    async def client(self, peer=CLIENT, origin=LAN):
        transport = httpx.ASGITransport(app=self.app, client=(peer, 49152))
        return await self.enterAsyncContext(httpx.AsyncClient(
            transport=transport, base_url=origin, headers={"Origin": origin}, trust_env=False))

    def denied(self, response):
        self.assertTrue(400 <= response.status_code < 500, response.status_code)

    async def token(self, client):
        response = await client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        token = TOKEN.search(response.text)
        self.assertIsNotNone(token)
        self.assertNotEqual(token[1], "@SESSION@")
        return token[1]

    async def code(self):
        response = await self.mac.post("/api/mobile/code", json={})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertRegex(data["code"], r"^[0-9]{8}$")
        self.assertEqual(data["ttl"], 300)
        return data["code"]

    async def pair(self, client=None, code=None):
        client = client or self.phone
        code = code or await self.code()
        result = await client.post("/pair", json={"code": code})
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.json()["ok"])
        cookie = result.headers["set-cookie"].lower()
        for attribute in ("httponly", "secure", "samesite=strict", "path=/"):
            self.assertIn(attribute, cookie)
        self.assertNotIn("domain=", cookie)
        self.assertEqual(result.headers["cache-control"], "no-store")
        self.denied(await client.get("/api/tasks"))  # 单独的 Cookie 不足以访问 API。
        client.headers[SESSION] = await self.token(client)
        self.assertEqual((await client.get("/api/tasks")).status_code, 200)
        return code

    async def test_unauthenticated_and_mac_only_endpoints(self):
        response = await self.phone.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(TOKEN.search(response.text))
        self.assertIn("pair.js", response.text)
        self.assertEqual((await self.phone.get("/assets/pair.js")).status_code, 200)
        for name in ("tasks", "memory", "logs", "devices", "settings", "overview", "mobile"):
            self.denied(await self.phone.get("/api/" + name))
        self.denied(await self.phone.post("/api/memory/save",
                                          json={"slot": "drink", "value": "茶", "revision": ""}))
        self.assertFalse(self.data.memory_path.exists())
        self.denied(await self.mac.post("/pair", json={"code": "12345678"}))
        self.denied(await self.phone.get("/api/tasks", headers={SESSION: self.mac.headers[SESSION]}))
        await self.pair()
        self.denied(await self.phone.get("/api/mobile"))
        for action, payload in (("toggle", {"enabled": False}), ("revoke", {}), ("code", {})):
            self.denied(await self.phone.post("/api/mobile/" + action, json=payload))
        self.denied(await self.mac.get("/api/tasks", headers={SESSION: self.phone.headers[SESSION]}))
        self.assertEqual((await self.mac.get("/api/mobile")).json()["count"], 1)

    async def test_dynamic_qr_is_url_only_and_not_served_to_phones(self):
        url = "/assets/phone-qr.svg"
        with patch.object(admin, "owner_connection", return_value=False):
            self.denied(await self.mac.get(url))
        if lan.qrcode:
            with patch.object(lan.qrcode, "make", wraps=lan.qrcode.make) as generate:
                response = await self.mac.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertIn("image/svg+xml", response.headers["content-type"])
                self.assertIn(b"<svg", response.content)
                self.assertEqual(generate.call_args.args, (LAN + "/",))
        with patch.object(lan, "qrcode", None):
            self.assertFalse((await self.mac.get("/api/mobile")).json()["qr"])
            self.assertEqual((await self.mac.get(url)).status_code, 404)
        await self.pair()
        self.denied(await self.phone.get(url))

    async def test_subnet_tls_host_and_forwarded_headers(self):
        code = await self.code()
        for peer, url in (("192.168.2.2", LAN), ("203.0.113.10", LAN), (CLIENT, MAC),
                          (CLIENT, LAN.replace("https:", "http:")), (CLIENT, "https://127.0.0.1:8771")):
            with self.subTest(peer=peer, url=url):
                client = await self.client(peer, url)
                client.headers.update({"X-Forwarded-For": CLIENT, "X-Forwarded-Proto": "https",
                                       "X-Forwarded-Host": "192.168.1.10:8772"})
                self.denied(await client.get("/"))
                self.denied(await client.post("/pair", json={"code": code}))
        self.denied(await self.phone.get("/", headers={"Host": "untrusted.invalid:8772"}))
        await self.pair(code=code)

    async def test_origin_checks_before_pairing_and_on_authenticated_writes(self):
        code = await self.code()
        no_origin = await self.client()
        del no_origin.headers["Origin"]
        self.denied(await no_origin.post("/pair", json={"code": code}))
        headers = ({"Origin": "https://invalid.example"}, {"Origin": MAC}, {"Origin": "null"},
                   {"Host": "127.0.0.1:8771"}, {"Content-Type": "text/plain"}, {"Sec-Fetch-Site": "cross-site"})
        for bad in headers:
            self.denied(await self.phone.post("/pair", json={"code": code}, headers=bad))
        await self.pair(code=code)
        for bad in (*headers, {SESSION: self.mac.headers[SESSION]}):
            self.denied(await self.phone.post("/api/logout", json={}, headers=bad))
        self.assertEqual((await self.phone.get("/api/tasks")).status_code, 200)
        other = await self.client()
        self.denied(await other.get("/api/tasks", headers={SESSION: self.phone.headers[SESSION]}))

    async def test_single_use_and_five_wrong_entries_invalidate_code(self):
        code = await self.code()
        wrong = f"{(int(code) + 1) % 100000000:08d}"
        for _ in range(5):
            self.denied(await self.phone.post("/pair", json={"code": wrong}))
        self.denied(await self.phone.post("/pair", json={"code": code}))
        used = await self.pair()
        other = await self.client("192.168.1.63")
        self.denied(await other.post("/pair", json={"code": used}))

    async def test_logout_revokes_session_and_revoke_all_invalidates_pending_code(self):
        await self.pair()
        other = await self.client("192.168.1.63")
        await self.pair(other)
        name = next(iter(self.phone.cookies))
        cookie = self.phone.cookies.get(name)
        self.assertEqual((await self.phone.post("/api/logout", json={})).status_code, 200)
        self.denied(await self.phone.get("/api/tasks", headers={"Cookie": f"{name}={cookie}"}))
        self.assertEqual((await other.get("/api/tasks")).status_code, 200)
        code = await self.code()
        result = await self.mac.post("/api/mobile/revoke", json={})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["count"], 0)
        self.denied(await other.get("/api/tasks"))
        self.denied(await self.phone.post("/pair", json={"code": code}))
        self.assertEqual((await self.mac.get("/api/tasks")).status_code, 200)

    async def test_pairing_and_session_deadlines(self):
        code = await self.code()
        with patch("admin_mobile.time", wraps=time) as clock:
            clock.monotonic.return_value = time.monotonic() + 301
            self.denied(await self.phone.post("/pair", json={"code": code}))
        await self.pair()
        with patch("admin_mobile.time", wraps=time) as clock:
            clock.monotonic.return_value = time.monotonic() + 7*86400 + 1
            self.denied(await self.phone.get("/api/tasks"))
            self.assertEqual((await self.mac.get("/api/mobile")).json()["count"], 0)

    async def test_paired_phone_and_mac_share_test_database_without_actuation(self):
        await self.pair()
        text = "十分钟后开灯"
        preview = await self.phone.post("/api/tasks/preview", json={"text": text})
        self.assertEqual(preview.status_code, 200)
        self.assertFalse(self.data.tasks())
        create = await self.phone.post("/api/tasks/create",
                                       json={"text": text, "revision": preview.json()["revision"]})
        self.assertEqual(create.status_code, 200)
        row, = (await self.mac.get("/api/tasks")).json()
        self.assertEqual(create.json()["task"], row)
        cancel = await self.phone.post("/api/tasks/cancel", json={"id": row["id"], "due": row["due"]})
        self.assertEqual(cancel.status_code, 200)
        self.assertFalse(self.data.tasks())

        save = await self.phone.post("/api/memory/save",
                                     json={"slot": "drink", "value": "茶", "revision": ""})
        self.assertEqual(save.status_code, 200)
        item, = (await self.mac.get("/api/memory")).json()
        self.assertEqual(item["value"], "茶")
        remove = await self.phone.post("/api/memory/forget",
                                       json={"slot": item["slot"], "revision": item["revision"]})
        self.assertEqual(remove.status_code, 200)
        self.assertFalse(self.data.memory())
        self.execute.assert_not_called()
