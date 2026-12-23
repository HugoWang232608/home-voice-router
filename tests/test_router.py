from tests.fixtures import Fixtures
"""Offline tests: both HA-MCP and DeepSeek are mocked."""
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
import httpx
from router import make_app
from agent import planner
from agent.intents import Action, local, normalize, direct
from agent.router import Router
from configuration import DIALOGUE, IDS, Invalid
from tools.discovery import catalog
from policy.validator import checked
from dataclasses import replace
import settings


class LocalTests(Fixtures, unittest.TestCase):

    def test_examples(self):
        for text, expected in [
            ("打开家里的挂灯。", [Action("lamp", "on")]),
            ("关灯", [Action("lamp", "off")]),
            ("帮我把风扇关掉", [Action("fan", "off")]),
            ("空调调到二十六度半", [Action("ac", "temperature", 26.5)]),
            ("空调二十六点五度", [Action("ac", "temperature", 26.5)]),
            ("空调制冷26度", [Action("ac", "cool"), Action("ac", "temperature", 26)]),
            ("打开空调", [Action("ac", "on")]),
            ("空调制热模式", [Action("ac", "heat")]),
            ("挂灯调到30%", [Action("lamp", "brightness", 30)]),
            ("把挂灯亮度调到百分之三十", [Action("lamp", "brightness", 30)]),
            ("室温多少度", [Action("ac", "status")]),
            ("灯开了吗？", [Action("lamp", "status")]),
        ]:
            with self.subTest(text=text):
                self.assertEqual(local(normalize(text)), expected)

    def test_no_local(self):
        for text in ["不要开灯", "不要把空调关掉", "开灯是什么意思", "假如开灯", "帮我关掉客厅的灯",
                     "打开热水器指示灯", "十分钟后关风扇", "关灯然后打开空调", "关闭所有灯", "灯带开"]:
            self.assertFalse(local(normalize(text)), text)

    def test_bounds(self):
        for phrase in ["空调15度", "空调32度", "空调26.2度", "挂灯调到101%", "挂灯调到0%"]:
            with self.assertRaises(Invalid):
                direct(normalize(phrase), catalog())

    def test_malicious_model(self):
        for act in [{"device": "all", "op": "off"}, {"device": "fan", "op": "heat"},
                    {"device": "lamp", "op": "off", "entity_id": "light.unrelated"},
                    {"device": "ac", "op": "temperature", "value": float("nan")},
                    {"device": "lamp", "op": "brightness", "value": True},
                    {"device": "ac", "op": "turn_on", "data": {"area_id": "all"}}]:
            with self.assertRaises(Invalid):
                checked({"actions": [act]}, catalog())

    def test_config(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "entries"
            dst = Path(td) / "private" / "settings.json"
            src.write_text(json.dumps({"data": {"entries": [{"domain": "ha_mcp_tools",
                "data": {"admin_token": "never-store", "secret_path": "/private_example"}}]}}))
            with patch.object(settings, 'STORE', dst), patch.object(settings, 'HA', src), patch.object(settings, 'getpass', return_value=""):
                settings.setup()
                self.assertNotIn("never-store", dst.read_text())
                self.assertEqual(settings.load_settings()["path"], "/private_example")
                self.assertEqual(dst.stat().st_mode & 0o777, 0o600)


class FlowTests(Fixtures, unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.cfg = dict(path="/private_test", token="abc", deepseek_key="synthetic")
        self.calls = []
        self.cloud = []
        self.proposal = [{"device": "lamp", "op": "off"}, {"device": "fan", "op": "off"}]
        self.sse = True
        self.simulate_error = False
        self.app = make_app(self.cfg, httpx.MockTransport(self.mock))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()

    def mock(self, request):
        x = json.loads(request.content)
        if request.url.host == "api.deepseek.com":
            self.cloud.append(x)
            self.assertNotIn("private_test", str(x))
            for eid in IDS.values():
                self.assertNotIn(eid, str(x))
            reply = {"content": "你好。"}
            if self.proposal:
                reply = {"tool_calls": [{"function": {"name": "room_plan",
                    "arguments": json.dumps({"actions": self.proposal})}}]}
            return httpx.Response(200, json={"choices": [{"message": reply}]})
        self.assertEqual(str(request.url), "http://127.0.0.1:9584/private_test")
        if x["method"] == "initialize":
            return httpx.Response(200, json={"id": x["id"], "result": {"protocolVersion": "2025-06-18"}})
        self.assertEqual(request.headers["MCP-Protocol-Version"], "2025-06-18")
        if x["method"] == "notifications/initialized":
            return httpx.Response(202)
        self.assertEqual(x["method"], "tools/call")
        p = x["params"]
        self.calls.append(p)
        self.assertIn(p["arguments"]["entity_id"], IDS.values())
        if self.simulate_error:
            result = {"isError": True}
        elif p["name"] == "ha_get_state":
            result = {"content": [{"type": "text", "text": json.dumps({"data": {
                "entity_id": p["arguments"]["entity_id"], "state": "heat", "attributes": {
                    "temperature": 26, "current_temperature": 23}}})}]}
        else:
            self.assertEqual(p["name"], "ha_call_service")
            result = {"isError": False, "structuredContent": {"success": True}}
        packet = {"jsonrpc": "2.0", "id": x["id"], "result": result}
        if self.sse:
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                text=": ping\n\nevent: message\ndata: " + json.dumps(packet) + "\n\n")
        return httpx.Response(200, json=packet)

    async def say(self, s):
        r = await self.client.post("/v1/chat/completions", headers={"Authorization": "Bearer abc"},
                 json={"messages": [{"role": "user", "content": [{"type": "text", "text": s}]}]})
        self.assertEqual(r.status_code, 200)
        return r.json()["choices"][0]["message"]["content"]

    async def test_auth(self):
        r = await self.client.post("/v1/chat/completions", json={})
        self.assertEqual(r.status_code, 401)
        self.assertEqual(self.calls, [])

    async def test_history(self):
        answer = await self.say("最近对话历史：\n用户：开灯\n助手：好的。\n当前用户：关风扇。")
        self.assertIn("关闭风扇", answer)
        self.assertEqual(self.calls[0]["arguments"]["entity_id"], IDS["fan"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.cloud, [])

    async def test_ac(self):
        self.sse = False
        await self.say("空调制热26.5度")
        self.assertEqual([x["arguments"]["service"] for x in self.calls], ["set_hvac_mode", "set_temperature"])
        self.assertEqual(self.calls[1]["arguments"]["data"], {"temperature": 26.5})

    async def test_state(self):
        answer = await self.say("空调现在多少度")
        self.assertIn("26度", answer)
        self.assertIn("23度", answer)
        self.assertEqual(self.calls[0]["name"], "ha_get_state")
        self.assertFalse(self.cloud)

    async def test_confirm_once(self):
        self.assertIn("确认执行", await self.say("帮我准备睡觉"))
        self.assertFalse(self.calls)
        await self.say("确认执行")
        self.assertEqual(len(self.calls), 2)
        await self.say("确认执行")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.cloud), 1)

    async def test_fail_stop(self):
        self.simulate_error = True
        self.assertIn("未确认", await self.say("空调制冷26度"))
        self.assertEqual(len(self.calls), 1)

    async def test_rejected(self):
        for text in ["不要开灯", "假如我关灯", "把客厅的灯关了", "打开指示灯", "开灯是什么意思"]:
            await self.say(text)
            await self.say("确认执行")
        self.assertEqual(self.calls, [])

    async def test_cancel_and_expiry(self):
        await self.say("我要睡觉了帮我调整环境")
        await self.say("取消")
        await self.say("确认执行")
        await self.say("我要睡觉了帮我调整环境")
        router = self.app.state.router
        router.pending = replace(router.pending, expires=0)
        await self.say("确认执行")
        self.assertFalse(self.calls)

    async def test_cloud_chat(self):
        self.proposal = None
        self.assertEqual(await self.say("你好"), "你好。")
        self.assertFalse(self.calls)

    async def test_invalid_plan_atomic(self):
        self.proposal.append({"device": "ac", "op": "temperature", "value": 33})
        await self.say("我要睡觉了")
        await self.say("确认执行")
        self.assertFalse(self.calls)

    async def test_no_key(self):
        self.app.state.router.key = ""
        await self.say("开灯")
        await self.say("你好")
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.cloud)

    async def test_native_followup_keeps_tools_disabled(self):
        self.proposal = None
        messages = [
            {"role": "user", "content": "明天天气怎么样"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "{\"weather\":\"晴\"}"},
        ]
        r = await self.client.post("/v1/chat/completions", headers={"Authorization": "Bearer abc"},
                 json={"messages": messages, "tools": [{"type": "function",
                       "function": {"name": "get_weather", "parameters": {}}}]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["choices"][0]["message"]["content"], "你好。")
        self.assertEqual(self.cloud[-1]["thinking"], {"type": "disabled"})
        self.assertNotIn("tools", self.cloud[-1])


class SensorSpeechTests(Fixtures, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cfg = dict(path="/private_test", token="abc", deepseek_key="synthetic")
        self.calls = []
        self.app = make_app(self.cfg, httpx.MockTransport(self.mock))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()

    def mock(self, request):
        x = json.loads(request.content)
        if x["method"] == "initialize":
            return httpx.Response(200, json={"id": x["id"], "result": {"protocolVersion": "2025-06-18"}})
        if x["method"] == "notifications/initialized":
            return httpx.Response(202)
        p = x["params"]
        self.calls.append(p)
        result = {"content": [{"type": "text", "text": json.dumps({"data": {
            "entity_id": p["arguments"]["entity_id"], "state": "22", "attributes": {}}})}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": x["id"], "result": result})

    async def say(self, s):
        r = await self.client.post("/v1/chat/completions", headers={"Authorization": "Bearer abc"},
                 json={"messages": [{"role": "user", "content": s}]})
        self.assertEqual(r.status_code, 200)
        return r.json()["choices"][0]["message"]["content"]

    async def test_sensor_speech(self):
        async def fake(key, transport, current, raw):
            self.assertIn("温度", raw)
            return "现在房间温度22度，湿度50%。"
        with patch("agent.planner.narrate", fake):
            answer = await self.say("查一下房间气候")
        self.assertEqual(answer, "现在房间温度22度，湿度50%。")
        self.assertEqual(len(self.calls), 2)

    async def test_sensor_speech_fallback(self):
        async def broken(key, transport, current, raw):
            raise httpx.ConnectError("offline")
        with patch("agent.planner.narrate", broken):
            answer = await self.say("查一下房间气候")
        self.assertIn("温度", answer)


class WebSearchTests(Fixtures, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.chat = []
        self.search_requests = []
        self.fetch_requests = []
        self.search_status = 200
        self.first = {"tool_calls": [{"id": "call_w", "type": "function",
                    "function": {"name": "web_search", "arguments": json.dumps({"query": "今天 科技 新闻"})}}]}
        self.final = {"content": "今天有**科技新闻**。"}

    def transport(self):
        def handler(request):
            body = json.loads(request.content)
            if request.url.host == "api.deepseek.com" and request.url.path == "/v1/tools/search":
                self.search_requests.append(body)
                if self.search_status != 200:
                    return httpx.Response(self.search_status, json={"error": {"message": "fail"}})
                return httpx.Response(200, json={"results": [
                    {"title": "科技新闻标题", "site_name": "示例新闻", "date": "2026-12-22",
                     "url": "https://example.com/news", "summary": "今天发布了新的科技产品。"}]})
            if request.url.host == "api.deepseek.com" and request.url.path == "/v1/tools/fetch":
                self.fetch_requests.append(body)
                return httpx.Response(200, json={"title": "示例页面", "content": "页面正文"})
            self.chat.append(body)
            if len(self.chat) == 1:
                return httpx.Response(200, json={"choices": [{"message": self.first}]})
            return httpx.Response(200, json={"choices": [{"message": self.final}]})
        return httpx.MockTransport(handler)

    async def test_prepare_uses_local_web_functions(self):
        cat = catalog()
        native = [{"type": "function", "function": {"name": "get_weather", "parameters": {}}}]
        context, tools, _ = planner.prepare(cat, native, "", "今天有什么科技新闻？")
        names = [t["function"]["name"] for t in tools if t.get("type") == "function"]
        self.assertIn("web_search", names)
        self.assertIn("web_fetch", names)
        self.assertNotIn("deepseek_web_search", [t.get("type") for t in tools])
        await planner.infer("synthetic", self.transport(), context, tools)
        sent = self.chat[-1]
        self.assertIn("web_search", [t["function"]["name"] for t in sent["tools"]])
        self.assertEqual(sent["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", sent)

    async def test_disabled_web_search(self):
        with patch.dict(DIALOGUE, {"web_search": False}):
            _, tools, _ = planner.prepare(catalog(), [], "", "你好")
        names = [t["function"]["name"] for t in tools if t.get("type") == "function"]
        self.assertNotIn("web_search", names)
        self.assertNotIn("web_fetch", names)

    async def test_web_loop_executes_search_and_feeds_model(self):
        router = Router({"token": "test", "path": "/test", "deepseek_key": "mock"}, self.transport())
        reply = await router.turn({
            "messages": [{"role": "user", "content": "查一下今天有什么科技新闻"}],
            "tools": [{"type": "function", "function": {"name": "get_weather", "parameters": {}}}],
        })
        message = reply["choices"][0]["message"]
        self.assertEqual(message["content"], "今天有科技新闻。")
        self.assertNotIn("tool_calls", message)
        self.assertEqual(self.search_requests[0]["query"], "今天 科技 新闻")
        self.assertEqual(len(self.chat), 2)
        tool_message = self.chat[1]["messages"][-1]
        self.assertEqual(tool_message["role"], "tool")
        self.assertIn("今天发布了新的科技产品", tool_message["content"])
        self.assertIn("科技新闻标题", tool_message["content"])

    async def test_web_loop_executes_fetch(self):
        self.first = {"tool_calls": [{"id": "call_f", "type": "function",
                    "function": {"name": "web_fetch", "arguments": json.dumps({"url": "https://example.com/a"})}}]}
        self.final = {"content": "网页说页面正文。"}
        router = Router({"token": "test", "path": "/test", "deepseek_key": "mock"}, self.transport())
        reply = await router.turn({"messages": [{"role": "user", "content": "总结一下 https://example.com/a"}]})
        self.assertEqual(reply["choices"][0]["message"]["content"], "网页说页面正文。")
        self.assertEqual(self.fetch_requests[0]["url"], "https://example.com/a")
        self.assertIn("页面正文", self.chat[1]["messages"][-1]["content"])

    async def test_web_error_is_returned_to_model(self):
        self.search_status = 500
        self.final = {"content": "联网服务暂时不可用，请稍后再试。"}
        router = Router({"token": "test", "path": "/test", "deepseek_key": "mock"}, self.transport())
        reply = await router.turn({"messages": [{"role": "user", "content": "查一下今天有什么科技新闻"}]})
        self.assertEqual(reply["choices"][0]["message"]["content"], "联网服务暂时不可用，请稍后再试。")
        self.assertIn("联网服务暂时不可用", self.chat[1]["messages"][-1]["content"])

    async def test_mixed_web_and_local_calls_are_handled(self):
        self.first["tool_calls"].append({"id": "call_l", "type": "function",
                    "function": {"name": "room_overview", "arguments": json.dumps({"kind": "on"})}})
        router = Router({"token": "test", "path": "/test", "deepseek_key": "mock"}, self.transport())
        reply = await router.turn({"messages": [{"role": "user", "content": "查一下今天有什么科技新闻"}]})
        self.assertEqual(reply["choices"][0]["message"]["content"], "今天有科技新闻。")
        self.assertEqual(len(self.search_requests), 1)
        tool_messages = [m for m in self.chat[1]["messages"] if m.get("role") == "tool"]
        self.assertEqual(len(tool_messages), 2)
        self.assertIn("本轮不能同时调用本地工具", tool_messages[1]["content"])


if __name__ == "__main__":
    unittest.main()
