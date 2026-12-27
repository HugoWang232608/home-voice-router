"""通过真实 ASGI 生命周期、临时 SQLite 和模拟 HA 验证本地记忆。"""
from contextlib import asynccontextmanager, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from configuration import DIALOGUE, IDS, PERMISSIONS
from agent.preview import explain
from main import make_app
from tests.fixtures import Fixtures
from tools import discovery


SAVE_AC = "记住我喜欢空调26度"
ASK_AC = "我喜欢空调多少度"
APPLY_AC = "把空调调到我喜欢的温度"
SHOW = "你记住了什么"
CLEAR = "清空所有记忆"


class PreferenceTests(Fixtures, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "private" / "memory.sqlite3"
        self.logs = self.enterContext(redirect_stdout(StringIO()))
        self.ha = []
        self.cloud = []
        self.temperature = 23

    @asynccontextmanager
    async def session(self, *, schedules=False):
        cfg = {"token": "test", "path": "/mock-ha", "deepseek_key": "mock"}
        app = make_app(cfg, transport=httpx.MockTransport(self.respond), memory_path=self.path,
                       schedule_path=self.path.with_name("schedules.sqlite3") if schedules else None)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                         headers={"Authorization": "Bearer test"}) as self.client:
                yield app.state.router

    def respond(self, request):
        packet = json.loads(request.content)
        if request.url.host == "api.deepseek.com":
            self.cloud.append(packet)
            self.assertEqual(request.url.path, "/chat/completions")
            return httpx.Response(200, json={"choices": [{"message": {"content": "你好。"}}]})
        self.assertEqual(str(request.url), "http://127.0.0.1:9584/mock-ha")
        if packet["method"] == "initialize":
            data = {"protocolVersion": "2025-06-18"}
        elif packet["method"] == "notifications/initialized":
            return httpx.Response(202)
        else:
            self.assertEqual(packet["method"], "tools/call")
            params = packet["params"]
            args = params["arguments"]
            self.assertEqual(args["entity_id"], IDS["ac"])
            if params["name"] == "ha_get_state":
                self.ha.append(("read", self.temperature))
                payload = {"entity_id": IDS["ac"], "state": "cool",
                           "attributes": {"temperature": self.temperature, "current_temperature": 20}}
            else:
                self.assertEqual(params["name"], "ha_call_service")
                self.assertEqual(args["service"], "set_temperature")
                self.assertEqual(set(args["data"]), {"temperature"})
                self.temperature = args["data"]["temperature"]
                self.ha.append(("write", self.temperature))
                payload = {"success": True}
            data = {"structuredContent": payload}
        return httpx.Response(200, json={"id": packet["id"], "result": data})

    async def say(self, text, *history, speaker=False):
        messages = [*history, {"role": "user", "content": text}]
        body = {"messages": messages}
        if speaker:
            body["tools"] = [{"type": "function", "function": {"name": "end_conversation"}}]
        response = await self.client.post("/v1/chat/completions", json=body)
        self.assertEqual(response.status_code, 200)
        message = response.json()["choices"][0]["message"]
        self.assertFalse(message.get("tool_calls"))
        self.assertTrue(message["content"])
        return message["content"]

    def assert_local_only(self):
        self.assertEqual(self.ha, [])
        self.assertEqual(self.cloud, [])

    async def test_restart_upsert_and_file_permissions(self):
        async with self.session():
            await self.say(SAVE_AC)
            self.assertIn("26", await self.say(ASK_AC))
            await self.say("记住我喜欢把空调调到二十五度")
            await self.say("记住我喜欢的灯光亮度是40%")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.path.read_bytes().startswith(b"SQLite format 3"))
        async with self.session():
            self.assertIn("25", await self.say(ASK_AC))
            saved = await self.say(SHOW)
            self.assertIn("25", saved)
            self.assertIn("40", saved)
            self.assertNotIn("26", saved)
        self.assert_local_only()

    async def test_name_interest_selective_delete_and_clear(self):
        async with self.session():
            await self.say("记住我叫小明")
            await self.say("记住我喜欢喝咖啡")
            await self.say(SAVE_AC)
            self.assertIn("小明", await self.say("我叫什么"))
            await self.say("忘记我的空调偏好")
            saved = await self.say(SHOW)
            self.assertIn("小明", saved)
            self.assertIn("咖啡", saved)
            self.assertNotIn("26", saved)
            await self.say(APPLY_AC)
            await self.say(CLEAR)
        async with self.session():
            self.assertNotRegex(await self.say(SHOW), r"小明|咖啡|26")
            self.assertNotIn("小明", await self.say("我叫什么"))
        self.assert_local_only()
        self.assertNotRegex(self.logs.getvalue(), r"小明|咖啡")

    async def test_explicit_application_only_once_then_readback(self):
        async with self.session():
            await self.say(APPLY_AC)
            await self.say(SAVE_AC)
            await self.say(ASK_AC)
            self.assert_local_only()
            await self.say(APPLY_AC)
        self.assertEqual(self.ha, [("write", 26), ("read", 26)])
        self.assertFalse(self.cloud)

    async def test_apply_saved_value_respects_voice_confirmation(self):
        async with self.session():
            await self.say(SAVE_AC)
            self.assert_local_only()
            with patch.dict(PERMISSIONS, immediate={}):
                prompt = await self.say(APPLY_AC, speaker=True)
                self.assertIn("确认执行", prompt)
                self.assert_local_only()
                await self.say(f"最近对话历史：\n用户：{APPLY_AC}\n助手：{prompt}\n当前用户：确认执行。", speaker=True)
        self.assertEqual(self.ha, [("write", 26), ("read", 26)])
        self.assertFalse(self.cloud)

    async def test_slot_number_forget_and_all_supported_slots(self):
        async with self.session():
            for text in ("记住我喜欢的音乐是民谣", "记住我的风扇风速是百分之四十",
                         "记住我喜欢的音箱音量是30%", "记住我的空调偏好是二十六度半"):
                await self.say(text)
            answer = await self.say(SHOW)
            for marker in ("民谣", "40%", "30%", "26.5度"):
                self.assertIn(marker, answer)
            self.assertIn("26.5", await self.say("你记得我喜欢空调多少度吗"))
            await self.say("删除第七条记忆")
            self.assertNotIn("30%", await self.say(SHOW))
            self.assertIn("40%", await self.say(SHOW))
        self.assert_local_only()

    async def test_disabled_and_broken_store_stay_local(self):
        with patch.dict(DIALOGUE, {"local_memory": False}):
            async with self.session():
                self.assertIn("关闭", await self.say(SAVE_AC))
                self.assertIn("关闭", await self.say(APPLY_AC))
            self.assertFalse(self.path.exists())
        self.path.mkdir(parents=True)
        async with self.session(schedules=True) as router:
            self.assertIn("不可用", await self.say(SAVE_AC))
            self.assertIn("不可用", await self.say(APPLY_AC))
            self.assertIsNotNone(router.scheduler)
        self.assert_local_only()

    async def test_preview_and_native_summary_do_not_disclose_memories(self):
        self.assertNotIn("小明", await explain("记住我叫小明"))
        self.assertFalse(self.path.exists())
        async with self.session():
            packed = "最近对话历史：\n用户：你记住了什么\n助手：称呼是小明。\n当前用户：明天天气"
            messages = [{"role": "user", "content": packed},
                        {"role": "assistant", "content": None, "tool_calls": [{"id": "weather",
                         "type": "function", "function": {"name": "get_weather", "arguments": "{}"}}]},
                        {"role": "tool", "tool_call_id": "weather", "content": "晴"}]
            response = await self.client.post("/v1/chat/completions", json={"messages": messages})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(self.cloud), 1)
            self.assertNotIn("小明", str(self.cloud))
            self.assertIn("明天天气", str(self.cloud))

    async def test_unauthorized_clear_fails_and_valid_clear_preserves_schedules(self):
        async with self.session(schedules=True) as router:
            await self.say("十分钟后打开空调")
            jobs = router.scheduler.store.tasks()
            self.assertEqual(len(jobs), 1)
            await self.say(SAVE_AC)
            response = await self.client.post("/v1/chat/completions",
                headers={"Authorization": "Bearer invalid"},
                json={"messages": [{"role": "user", "content": CLEAR}]})
            self.assertEqual(response.status_code, 401)
            self.assertIn("26", await self.say(ASK_AC))
            await self.say(CLEAR)
            self.assertNotIn("26", await self.say(ASK_AC))
            self.assertEqual(router.scheduler.store.tasks(), jobs)
        self.assert_local_only()

    async def test_current_scope_and_identity_override_saved_choice(self):
        async with self.session():
            await self.say(SAVE_AC)
            for blocked in ({"read_only_devices": ["空调"]}, {"deny_entities": [IDS["ac"]]}):
                with self.subTest(blocked=blocked), patch.dict(PERMISSIONS, blocked):
                    await self.say(APPLY_AC)
            changed = discovery.catalog()
            changed["ac"] = replace(changed["ac"], owner="replacement")
            with patch.object(discovery, "catalog", return_value=changed):
                await self.say(APPLY_AC)
        self.assertFalse(self.cloud)
        self.assertFalse([row for row in self.ha if row[0] == "write"])

    async def test_unsafe_and_ambiguous_inputs_never_change_preferences_or_schedule(self):
        async with self.session(schedules=True) as router:
            await self.say(SAVE_AC)
            before = await self.say(SHOW)
            self.assertIn("26", before)
            for text in ("记住我的密码是测试口令", "记住打开空调", "记住我喜欢空调35度",
                         "记住我喜欢的灯光亮度是120%", "不要记住我喜欢空调22度",
                         "记住我喜欢空调22度？", "记住每天八点打开空调", "不要清空所有记忆",
                         "明早八点" + APPLY_AC, "不要" + APPLY_AC, APPLY_AC + "？"):
                with self.subTest(text=text):
                    await self.say(text)
                    self.assertEqual(await self.say(SHOW), before)
                    self.assertFalse(router.scheduler.store.tasks())
                    self.assert_local_only()

    async def test_memory_answers_are_not_forwarded_in_either_history_format(self):
        async with self.session():
            await self.say("记住我叫小明")
            await self.say("记住我喜欢喝咖啡")
            saved = await self.say(SHOW)
            self.assertIn("小明", saved)
            self.assertIn("咖啡", saved)
            self.assert_local_only()
            await self.say("你好")
            await self.say(f"最近对话历史：\n用户：{SHOW}\n助手：{saved}\n当前用户：你好")
            await self.say("你好", {"role": "user", "content": "记住我叫小明"},
                           {"role": "assistant", "content": "已记住小明。"},
                           {"role": "user", "content": SHOW}, {"role": "assistant", "content": saved})
        self.assertEqual(len(self.cloud), 3)
        self.assertNotRegex(json.dumps(self.cloud, ensure_ascii=False), r"小明|咖啡")
        self.assertFalse(self.ha)
