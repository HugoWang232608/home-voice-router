from tests.fixtures import Fixtures
import unittest, json
from unittest.mock import patch
from tests import test_area as base
from agent import planner as r
from agent.router import Router
from agent.intents import room_question, normalize
from tools import discovery as a
from agent.planner import inventory, choice_map
from policy.validator import checked
from configuration import IDS


class TestInfo(Fixtures, unittest.IsolatedAsyncioTestCase):
    setUp = base.RoomTests.setUp
    mock = base.RoomTests.mock
    say = base.RoomTests.say

    async def test_exact(self):
        self.voice.key = ""
        for q in ["你能看见路由器的哪些状态？", "能看到路由器哪些信息", "路由器能查什么数据", "路由器有哪些指标", "路由器支持哪些功能"]:
            ans = await self.say(q)
            self.assertEqual(ans, "路由器可以查询下载速度、上传速度、连接设备数。", q)
        self.assertFalse(self.calls)

    async def test_followup(self):
        self.voice.key = ""
        ans = await self.say("你能看见路由器的哪些状态？")
        x = await self.say("最近对话历史：\n用户：你能看见路由器的哪些状态？\n助手：" + ans + "\n当前用户：那现在呢？")
        self.assertEqual(len(self.calls), 3)
        self.assertEqual({e.eid for e in self.cat.values() if e.parent == "路由器"}, {c["entity_id"] for c in self.calls})
        self.assertTrue(all(set(c) == {"entity_id"} for c in self.calls))
        self.assertNotIn("Mbps", x)

    async def test_metrics(self):
        self.voice.key = ""
        for q, n in [("现在路由器的上传速度是多少？", 1), ("路由器现在的网速怎么样", 2), ("路由器当前状态", 3), ("路由器连了多少台设备", 1)]:
            self.calls = []
            await self.say(q)
            self.assertEqual(len(self.calls), n)

    async def test_no_devices(self):
        self.assertIn("名单", await self.say("路由器连接了哪些设备？"))
        self.assertIn("没有开放控制", await self.say("你能控制路由器吗？"))
        self.assertFalse(self.calls)

    async def test_devices(self):
        self.voice.key = ""
        for p in {e.parent for e in self.cat.values()}:
            q = "你能看见" + p + "的哪些状态？"
            ans = await self.say(q)
            print(ans)
            self.assertTrue(ans.startswith(p + "可以查询"), q)
        self.assertFalse(self.calls)

    async def test_outside(self):
        self.assertIn("只管理", await self.say("你能查到客厅路由器的哪些状态？"))
        self.assertFalse(self.calls)

    async def test_unknown(self):
        self.args = [{"op": "status", "device": "wrong"}]
        with self.assertRaisesRegex(r.Invalid, "没匹配到"):
            await self.say("读一下不明确的设备")
        self.assertFalse(self.calls)

    async def test_schema(self):
        choices = r.choice_map(self.cat)
        self.assertEqual(len(choices), len(self.cat))
        tools = r.device_tools(self.cat, choices)
        payload = json.dumps(tools, ensure_ascii=False)
        for eid in IDS.values():
            self.assertNotIn(eid, payload)
        self.assertIn("路由器上传速度", payload)
        self.assertIn("device_info", payload)
        self.args = [dict(op="status", device="路由器上传速度")]
        self.assertIn("上传速度", await self.say("查一下第一项"))
        self.assertEqual(len(self.calls), 1)

    async def test_info_tool(self):
        reply = {"tool_calls": [{"function": {"name": "device_info", "arguments": json.dumps({"kind": "read", "device": "路由器"})}}]}
        with patch.object(self.voice, "llm", return_value=reply):
            self.assertIn("下载速度", await self.say("它能看到些什么呀"))
        self.assertFalse(self.calls)

    async def test_removed(self):
        without = {k: v for k, v in self.cat.items() if v.parent != "路由器"}
        with patch.object(a, "catalog", return_value=without):
            self.assertIn("没有匹配", await self.say("你能看见路由器的哪些状态？"))
        self.assertFalse(self.calls)
