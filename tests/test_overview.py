from tests.fixtures import Fixtures
import json, unittest, httpx, os, runpy
from unittest.mock import patch
from tools import discovery as a
from agent.planner import inventory, choice_map
from policy.validator import checked
from agent import planner as r
from agent.router import Router
from agent.intents import room_question, normalize


class TestOverview(Fixtures, unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.calls = []
        self.cat = a.catalog()
        self.rows = {v.eid: v for v in self.cat.values()}
        self.mockdata = {"热水器插座": "on", "智能音箱": "idle", "空气净化器": "on", "挂灯": "off", "风扇": "off", "空调": "heat", "充电站": "off"}
        self.router = Router({"token": "dummy", "path": "/test", "deepseek_key": "test"}, httpx.MockTransport(self.mock))

    def mock(self, request):
        self.assertEqual(request.url.host, "127.0.0.1")
        x = json.loads(request.content)
        if x["method"] == "notifications/initialized":
            return httpx.Response(202)
        if x["method"] == "initialize":
            result = {"protocolVersion": "2025-06-18"}
        else:
            self.assertEqual(x["params"]["name"], "ha_get_state")
            eid = x["params"]["arguments"]["entity_id"]
            self.assertIsInstance(eid, list)
            rows = {}
            for key in eid:
                self.calls.append(key)
                e = self.rows[key]
                value = self.mockdata[e.parent]
                if "C2口开关" in e.name:
                    value = "on"
                if value == "error":
                    continue
                actual = "switch.other_room" if value == "wrong" else key
                rows[key] = {"entity_id": actual, "state": "on" if value == "wrong" else value}
            result = {"structuredContent": {"data": {"states": rows}}}
        return httpx.Response(200, json={"id": x["id"], "result": result})

    async def ask(self, s):
        reply = await self.router.turn({"messages": [{"role": "user", "content": s}]})
        return reply["choices"][0]["message"]["content"]

    async def test_list(self):
        reply = await self.ask("最近对话历史：\n用户：我房间里现在有。\n助手：想问什么？\n当前用户：现在有哪些设备？")
        print(reply)
        self.assertIn("8台", reply)
        for d in set(a.NAMES.values()):
            self.assertEqual(reply.count(d), 1)
        self.assertFalse(self.calls)

    async def test_active(self):
        reply = await self.ask("你能看见我房间里哪些设备开着吗？")
        print(reply)
        self.assertIn("空调", reply)
        self.assertIn("热水器插座", reply)
        self.assertIn("空气净化器", reply)
        self.assertNotIn("加热", reply)
        self.assertNotIn("风扇", reply)
        self.assertIn("智能音箱空闲", reply)
        self.assertIn("C2口已开启", reply)
        self.assertEqual(len(set(self.calls)), 10)
        self.assertFalse(any("安心" in self.rows[e].name for e in self.calls))

    async def test_unknown(self):
        self.mockdata.update({"空调": "wrong", "风扇": "error", "挂灯": "unavailable", "智能音箱": "unknown"})
        reply = await self.ask("哪些设备在运行？")
        print(reply)
        self.assertIn("状态未知", reply)
        self.assertIn("空气净化器", reply)
        self.assertNotIn("空调", reply.split("。")[0])

    async def test_control(self):
        reply = await self.ask("你能控制哪些设备？")
        self.assertIn("7台", reply)
        self.assertNotIn("路由器", reply)
        self.assertFalse(self.calls)

    async def test_off(self):
        reply = await self.ask("有哪些设备是关着的？")
        self.assertIn("风扇", reply)
        self.assertNotIn("热水器", reply)
        self.assertNotIn("C2", reply)

    async def test_outside(self):
        self.assertIn("只管理", await self.ask("客厅哪些设备开着？"))
        self.assertFalse(self.calls)

    async def test_fragment(self):
        self.assertIn("想问", await self.ask("我房间里现在有。"))
        self.assertFalse(self.calls)

    async def test_scope(self):
        with patch.object(a, "catalog", side_effect=a.Invalid("拒绝")):
            self.assertIn("无法核对", await self.ask("现在有哪些设备？"))
        self.assertFalse(self.calls)

    async def test_mutation(self):
        with patch.object(a, "catalog", side_effect=[self.cat, {}]):
            with self.assertRaises(a.Invalid):
                await self.ask("哪些设备在运行？")
        self.assertFalse(self.calls)

    def test_entry(self):
        with patch("main.load_settings", return_value=dict(token="offline", path="/test", deepseek_key="")), patch("uvicorn.run") as start:
            with patch("sys.argv", ["router.py"]):
                runpy.run_path("router.py", run_name="__main__")
            start.assert_called_once()
            self.assertEqual(start.call_args.kwargs["port"], 8770)

    async def test_v2_words(self):
        for s in ['看下现在有哪些设备开着。', '看一下现在有哪些设备开着。', '帮我查下现在有哪些设备开着。', '能帮我看下房间里哪些设备还开着吗？', '最近对话历史：\n用户：关灯\n助手：已关灯\n当前用户：看下现在有哪些设备开着。']:
            self.calls.clear()
            result = await self.ask(s)
            self.assertEqual(len(set(self.calls)), 10, s)
            self.assertIn("空气净化器", result)

    async def test_v2_tool(self):
        from unittest.mock import AsyncMock
        async def model(messages, tools):
            self.assertIn("room_overview", [t["function"]["name"] for t in tools if t.get("type") == "function"])
            return {"tool_calls": [{"function": {"name": "room_overview", "arguments": '{"kind":"on"}'}}]}
        with patch.object(self.router, "llm", side_effect=model):
            self.assertIn("空气净化器", await self.ask("屋里还有啥没关的呀？"))
        self.assertEqual(len(self.calls), 10)

    async def test_v2_guard(self):
        reply = {"tool_calls": [{"function": {"name": "room_overview", "arguments": '{"kind":"on","device":"all"}'}}]}
        with patch.object(self.router, "llm", return_value=reply):
            with self.assertRaises(a.Invalid):
                await self.ask("我想看看家里情况")
        self.assertFalse(self.calls)
        for s in ['打开所有设备', '关闭空调', '别打开设备', '看看净化器温度', '把所有设备都关了', '看下空调开着吗']:
            self.assertIsNone(room_question(normalize(s)))
