"""Web 管理后台的临时队列和临时记忆库，禁止真实控制与外部请求。"""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from admin_data import AdminData
from agent import preferences, scheduler
from configuration import DIALOGUE, IDS, PERMISSIONS, Invalid
from tests.fixtures import Fixtures
from tools import discovery


class AdminTests(Fixtures, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(DIALOGUE, local_memory=True))
        self.data = AdminData(root / "test-jobs.db", root / "test-memory.db")
        self.now = datetime(2026, 12, 11, 7, 30, 0, 123456, tzinfo=scheduler.ZONE)
        self.enterContext(patch.object(scheduler, "local_now", side_effect=lambda: self.now))
        self.enterContext(patch("httpx.AsyncClient.send", side_effect=AssertionError("禁止网络")))
        self.enterContext(patch("tools.control.run", side_effect=AssertionError("禁止即时执行")))

    async def test_preview_register_list_and_cancel(self):
        self.assertEqual(self.data.memory(), [])
        self.assertEqual(self.data.tasks(), [])
        text = "每天早上八点把空调调到二十六度"
        preview = await self.data.preview_task(text)
        self.assertFalse(self.data.tasks_path.exists())
        self.assertFalse(self.data.memory_path.exists())
        self.assertEqual((preview["repeat"], preview["device"]), ("每天", "空调"))
        self.assertIn("26度", preview["description"])
        first = await self.data.create_task(text, preview["revision"])
        self.assertTrue(first["created"])
        self.assertFalse((await self.data.create_task(text, preview["revision"]))["created"])
        task, = self.data.tasks()
        self.assertEqual(task, first["task"])
        with self.assertRaises(Invalid):
            self.data.cancel_task(task["id"], task["due"] + 1)
        with closing(scheduler.Store(self.data.tasks_path)) as voice:
            voice.claim(self.now + timedelta(hours=1))
        with self.assertRaises(Invalid):
            self.data.cancel_task(task["id"], task["due"])
        next_task, = self.data.tasks()
        self.data.cancel_task(next_task["id"], next_task["due"])
        self.assertFalse(self.data.tasks())

    async def test_delays_are_anchored_and_cannot_be_substituted(self):
        text = "十分钟后开灯"
        preview = await self.data.preview_task(text)
        self.now += timedelta(seconds=17)
        for other in ("十分钟后关灯", "十分钟后开空调", "十一分钟后开灯"):
            with self.subTest(other=other), self.assertRaises(Invalid):
                await self.data.create_task(other, preview["revision"])
        self.assertFalse(self.data.tasks())
        result = await self.data.create_task(text, preview["revision"])
        self.assertEqual(result["task"]["due"], preview["due"])
        self.assertEqual(result["task"]["repeat"], "仅一次")
        self.now += timedelta(minutes=5)
        with self.assertRaises(Invalid):
            await self.data.create_task(text, preview["revision"])
        self.assertEqual(len(self.data.tasks()), 1)

    async def test_changed_device_and_permission(self):
        text = "十分钟后开灯"
        preview = await self.data.preview_task(text)
        cat = discovery.catalog()
        cat["lamp"] = replace(cat["lamp"], owner="replacement")
        with patch.object(discovery, "catalog", return_value=cat), self.assertRaises(Invalid):
            await self.data.create_task(text, preview["revision"])
        with patch.dict(PERMISSIONS, {"deny_entities": [IDS["lamp"]]}):
            with self.assertRaises(Invalid):
                await self.data.create_task(text, preview["revision"])
            with self.assertRaises(Invalid):
                self.data.save("brightness", "40", "")
        self.assertFalse(self.data.tasks())
        self.assertFalse(self.data.memory())

    async def test_invalid_and_unsafe(self):
        for text in ("现在开灯", "开空调", "早上八点开空调吗", "十分钟后不要开灯", "十分钟后开客厅的灯",
                     "十分钟后查询灯状态", "八点开灯九点关灯", "明早八点取消开空调", "记住明早八点开灯",
                     "10分钟后把空调调到99度", "明早八点联网搜索", "八点开灯和空调"):
            with self.subTest(text=text), self.assertRaises(Invalid):
                await self.data.preview_task(text)
        for rev in ("", "x", None, "0" * 64, "f" * 64):
            with self.assertRaises(Invalid):
                await self.data.create_task("每天八点开灯", rev)
        self.assertFalse(self.data.tasks_path.exists())

    def test_seven_preferences_and_no_exposed_identities(self):
        for slot, value in (("name", "小明"), ("drink", "咖啡"), ("music", "民谣"), ("temperature", "25.5"),
                            ("brightness", "80"), ("speed", "30"), ("volume", "25")):
            self.data.save(slot, value, "")
        rows = self.data.memory()
        self.assertTrue(all(set(item) == {"slot", "value", "label", "revision"} for item in rows))
        self.assertEqual([item["value"] for item in rows], ["小明", "咖啡", "民谣", "25.5度", "80%", "30%", "25%"])
        for item in rows:
            self.data.forget(item["slot"], item["revision"])
        self.assertFalse(self.data.memory())

    def test_competing_voice_update(self):
        self.data.save("temperature", "25", "")
        item, = self.data.memory()
        self.data.save("temperature", "26", item["revision"])
        new, = self.data.memory()
        self.assertEqual(new["value"], "26度")
        with closing(preferences.Store(self.data.memory_path)) as voice:
            voice.handle(preferences.parse("记住我喜欢空调二十四度"), discovery.catalog())
        for revision in ("", item["revision"], new["revision"]):
            with self.assertRaises(Invalid):
                self.data.forget("temperature", revision)
            with self.assertRaises(Invalid):
                self.data.save("temperature", "23", revision)
        self.assertEqual(self.data.memory()[0]["value"], "24度")

    def test_disabled_and_invalid_preferences(self):
        with patch.dict(DIALOGUE, {"local_memory": False}):
            with self.assertRaises(Invalid):
                self.data.memory()
            with self.assertRaises(Invalid):
                self.data.save("name", "小明", "")
            with self.assertRaises(Invalid):
                self.data.forget("name", "")
        self.assertFalse(self.data.memory_path.exists())
        for slot, value in (("name", "打开空调"), ("drink", "银行卡"), ("music", "<script>"),
                            ("temperature", "90"), ("brightness", "30%"), ("speed", "20.5"), ("other", "test")):
            with self.subTest(slot=slot), self.assertRaises(Invalid):
                self.data.save(slot, value, "")
        self.assertFalse(self.data.memory())
