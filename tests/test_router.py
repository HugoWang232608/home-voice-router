from tests.fixtures import Fixtures
"""Offline tests: both HA-MCP and DeepSeek are mocked."""
import json
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
import httpx
from router import make_app
from agent import planner
from agent.intents import Action, local, normalize, direct, SCHEDULE_UNSUPPORTED
from agent.preview import explain
from agent.router import Router
from configuration import DIALOGUE, IDS, INTENTS, Invalid
from tools.discovery import catalog
from policy.validator import checked
import settings


class LocalTests(Fixtures, unittest.TestCase):

    def test_examples(self):
        for text, expected in [
            ("打开家里的挂灯。", [Action("lamp", "on")]),
            ("小爱同学，打开家里的挂灯。", [Action("lamp", "on")]),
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
        self.states = {
            IDS["lamp"]: ("off", {}), IDS["fan"]: ("off", {}),
            IDS["ac"]: ("heat", {"temperature": 26, "current_temperature": 23}),
        }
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
            entity = p["arguments"]["entity_id"]
            state, attributes = self.states[entity]
            result = {"content": [{"type": "text", "text": json.dumps({"data": {
                "entity_id": entity, "state": state, "attributes": attributes}})}]}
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
        self.assertIn("风扇已关闭", answer)
        self.assertEqual(self.calls[0]["arguments"]["entity_id"], IDS["fan"])
        self.assertEqual([call["name"] for call in self.calls], ["ha_call_service", "ha_get_state"])
        self.assertEqual(self.cloud, [])

    async def test_ac(self):
        self.sse = False
        self.states[IDS["ac"]] = ("heat", {"temperature": 26.5})
        answer = await self.say("空调制热26.5度")
        self.assertIn("制热", answer)
        self.assertIn("26.5度", answer)
        writes = [call["arguments"] for call in self.calls if call["name"] == "ha_call_service"]
        self.assertEqual([call["service"] for call in writes], ["set_hvac_mode", "set_temperature"])
        self.assertEqual(writes[1]["data"], {"temperature": 26.5})

    async def test_state(self):
        answer = await self.say("空调现在多少度")
        self.assertIn("26度", answer)
        self.assertIn("23度", answer)
        self.assertEqual(self.calls[0]["name"], "ha_get_state")
        self.assertFalse(self.cloud)

    async def test_confirm_once(self):
        self.assertIn("确认执行", await self.say("帮我准备睡觉"))
        self.assertFalse(self.calls)
        answer = await self.say("确认执行")
        self.assertIn("挂灯已关闭", answer)
        self.assertIn("风扇已关闭", answer)
        self.assertEqual([call["name"] for call in self.calls], ["ha_call_service", "ha_get_state"] * 2)
        self.assertIn("没有待确认", await self.say("确认执行"))
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(len(self.cloud), 1)

    async def test_cancel_and_expiry(self):
        router = self.app.state.router
        for cancellation in ("取消", "确认执行？", None):
            self.assertIn("确认执行", await self.say("我要睡觉了帮我调整环境"))
            if cancellation:
                await self.say(cancellation)
            else:
                router.pending = replace(router.pending, expires=0)
            self.assertIn("没有待确认", await self.say("确认执行"))
            self.assertFalse(self.calls)

    @patch.dict(DIALOGUE, confirm_writes=False)
    async def test_direct_plan_once(self):
        answer = await self.say("帮我准备睡觉")
        self.assertIn("挂灯已关闭", answer)
        self.assertIn("风扇已关闭", answer)
        self.assertEqual([call["name"] for call in self.calls], ["ha_call_service", "ha_get_state"] * 2)
        self.assertIn("没有待确认", await self.say("确认执行"))
        self.assertEqual(len(self.calls), 4)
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

    async def test_old_commands_do_not_replay(self):
        for command in ("取消", "取消操作", "确认执行", "确认执行？"):
            await self.say("最近对话历史：\n用户：帮我准备睡觉\n助手：建议关闭挂灯。\n当前用户：" + command)
        self.assertFalse(self.calls)
        self.assertFalse(self.cloud)

    async def test_unavailable_scheduler_never_falls_back_to_immediate_control(self):
        self.proposal = [{"device": "ac", "op": "on"}]
        for text in (
            "在早上八点打开空调", "8点开空调", "晚上八点半打开空调", "八时一刻关闭空调",
            "请在 ０８：００ 打开空调。", "08:30开灯", "二十三点五十分关灯", "一点开风扇",
            "十分钟后开灯", "过半个钟打开空调", "30秒后开风扇", "打开空调一小时",
            "每个工作日开空调", "星期六关灯", "睡前关闭热水器", "等我回家再开空调",
            "空调定时开机", "帮我预约开灯", "八点把空调调到二十六点五度",
            "现在打开空调，半小时后关闭", "现在关灯，八点开空调", "下午帮我打开它",
        ):
            with self.subTest(text=text):
                self.assertIn("定时服务暂时不可用", await self.say(text))
                self.assertFalse(self.cloud)
                self.assertFalse(self.calls)

    async def test_schedule_rechecked_before_writing(self):
        plan = checked({"actions": [{"device": "ac", "op": "on"}]}, catalog())
        response = await self.app.state.router.dispatch(plan, "八点打开空调")
        self.assertEqual(response["choices"][0]["message"]["content"], SCHEDULE_UNSUPPORTED)
        self.assertFalse(self.calls)

    @patch.dict(DIALOGUE, confirm_writes=False)
    async def test_schedule_followup_and_fresh_immediate_request(self):
        history = "最近对话历史：\n用户：早上八点打开空调\n助手：" + SCHEDULE_UNSUPPORTED + "\n当前用户："
        self.proposal = [{"device": "ac", "op": "on"}]
        self.assertEqual(await self.say(history + "再调到二十六度"), SCHEDULE_UNSUPPORTED)
        self.assertFalse(self.cloud)
        self.assertFalse(self.calls)
        self.assertIn("空调已打开", await self.say(history + "现在打开空调"))
        self.assertEqual([call["name"] for call in self.calls], ["ha_call_service", "ha_get_state"])

    async def test_fresh_model_request_after_schedule_needs_confirmation_once(self):
        history = "最近对话历史：\n用户：早上八点打开空调\n助手：" + SCHEDULE_UNSUPPORTED + "\n当前用户："
        self.proposal = [{"device": "ac", "op": "on"}]
        self.assertIn("确认执行", await self.say(history + "现在打开空调"))
        self.assertEqual(len(self.cloud), 1)
        self.assertFalse(self.calls)
        self.assertIn("空调已打开", await self.say("确认执行"))
        self.assertIn("没有待确认", await self.say("确认执行"))
        self.assertEqual([call["name"] for call in self.calls], ["ha_call_service", "ha_get_state"])

    async def test_time_and_temperature_are_distinct(self):
        self.assertIn("08:00，打开空调", await explain("在早上八点打开空调"))
        self.assertIn("本地报时预览", await explain("现在几点了"))
        self.assertIn("get_current_time", await explain("纽约现在几点了"))
        self.assertIn("get_weather", await explain("明早八点天气怎么样"))
        self.assertIn("web_search", await explain("早上八点的科技新闻"))
        self.assertIn("相对调节预览", await explain("把灯调亮一点"))
        self.assertIn("相对调节预览", await explain("空调温度调低一点"))
        self.assertIn("-1度", await explain("最近对话历史：\n用户：打开空调\n助手：已打开。\n当前用户：再降一点"))
        self.assertIn("一台设备", await explain("空调和挂灯都调低一点"))
        self.assertIn("定时", await explain("一点钟打开空调"))
        for text in ("空调二十六点五度", "空调调到26.5度", "空调调到二十六度半"):
            self.assertIn("26.5度", await explain(text))

    async def test_schedule_guard_is_independent_of_model_and_rewrites(self):
        self.app.state.router.key = ""
        with patch.dict(INTENTS["rewrites"], {"八点开空调": "打开空调"}):
            self.assertIn("定时服务暂时不可用", await self.say("八点开空调"))
        self.assertFalse(self.cloud)
        self.assertFalse(self.calls)
        self.assertIn("空调已打开", await self.say("打开空调"))
        self.assertEqual([call["name"] for call in self.calls], ["ha_call_service", "ha_get_state"])

    async def test_cloud_chat(self):
        self.proposal = None
        self.assertEqual(await self.say("你好"), "你好。")
        self.assertFalse(self.calls)
        self.assertNotIn("tools", self.cloud[0])

    async def test_chat_cannot_dispatch_unsolicited_plan(self):
        self.assertIn("没有开放", await self.say("讲个故事"))
        self.assertFalse(self.calls)

    async def test_spoken_status_questions_block_incorrect_model_writes(self):
        self.proposal = [{"device": "ac", "op": "on"}]
        for text in ("空调现在是不是还开着呀", "你帮我确认空调开了没有呀", "看一下空调是否正常工作"):
            self.assertIn("没有执行操作", await self.say(text))
        self.assertFalse(self.calls)

    async def test_common_spoken_questions_read_state_locally(self):
        for text in ("空调开了没有啊", "空调开没开", "我想知道空调是否开着", "看看空调开着没"):
            self.assertIn("空调制热", await self.say(text))
        self.assertFalse(self.cloud)
        self.assertEqual([call["name"] for call in self.calls], ["ha_get_state"] * 4)

    async def test_scoped_plan_rejects_other_devices_atomically(self):
        self.assertIn("没匹配到", await self.say("帮我修改挂灯的特效"))
        self.assertFalse(self.calls)
        self.assertNotIn("风扇", str(self.cloud[0]["messages"][1:]))

    async def test_timings_contain_counters_only(self):
        captured = StringIO()
        self.proposal = None
        with redirect_stdout(captured):
            await self.say("请对比今天的两则科技新闻")
            await self.say("空调现在多少度")
        rows = [row for row in captured.getvalue().splitlines() if "ROUTER_TIMING" in row]
        self.assertEqual(len(rows), 2)
        self.assertIn("route=web tools=2 entities=0", rows[0])
        self.assertIn("route=local tools=0", rows[1])
        for row in rows:
            self.assertRegex(row, r"llm_ms=\d+ ha_ms=\d+ web_ms=\d+ total_ms=\d+ status=ok outcome=ok$")
            for private in ("查一下", "空调", "private_test", "synthetic", "科技新闻", *IDS.values()):
                self.assertNotIn(private, row)

    async def test_invalid_plan_atomic(self):
        self.proposal.append({"device": "ac", "op": "temperature", "value": 33})
        await self.say("我要睡觉了")
        await self.say("确认执行")
        self.assertFalse(self.calls)

    async def test_no_key(self):
        self.app.state.router.key = ""
        self.states[IDS["lamp"]] = ("on", {})
        await self.say("开灯")
        await self.say("你好")
        self.assertEqual([call["name"] for call in self.calls], ["ha_call_service", "ha_get_state"])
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


class SelectionTests(Fixtures, unittest.TestCase):
    def setUp(self):
        self.cat = catalog()
        self.offered = [{"type": "function", "function": {"name": name}} for name in planner.NATIVE]

    def select(self, text, history=""):
        context, tools, choices = planner.prepare(self.cat, self.offered, history, text)
        return context, {tool["function"]["name"] for tool in tools}, {self.cat[key].parent for key in choices.values()}

    def test_greetings_and_stories(self):
        for text in ("你好", "小爱同学，你好！", "你是谁", "帮我讲个故事"):
            context, names, parents = self.select(text)
            self.assertEqual(context, [{"role": "user", "content": text}])
            self.assertFalse(names | parents)

    def test_only_named_devices_and_aliases(self):
        for text, expected in (("把灯调暗一点", {"挂灯"}), ("修改空净和电风扇", {"空气净化器", "风扇"})):
            context, names, parents = self.select(text)
            self.assertEqual(names, {"device_info", "room_plan"})
            self.assertEqual(parents, expected)
            self.assertNotIn("路由器", str(context))
        _, names, parents = self.select("帮我准备睡觉")
        self.assertIn("room_overview", names)
        self.assertEqual(parents, {entry.parent for entry in self.cat.values()})

    def test_followup_and_topic_change(self):
        history = "最近对话历史：\n用户：把空调调到26度\n助手：已调到26度。"
        _, _, parents = self.select("再降一度", history)
        self.assertEqual(parents, {"空调"})
        for text in ("今天有什么新闻", "那今天的新闻呢", "联网查一下挂灯的价格", "小米空调最新价格", "我想买空调推荐一款"):
            context, names, parents = self.select(text, history)
            self.assertEqual(names, planner.WEB_FUNCTIONS)
            self.assertFalse(parents)
            self.assertEqual(context, [{"role": "user", "content": text}])

    def test_followups_do_not_widen_scope(self):
        history = "最近对话历史：\n用户：空调制热26度\n助手：已设置。\n用户：再降一度\n助手：已调整。"
        for text in ("再降一度", "帮我关掉它", "调成二十八度"):
            _, names, parents = self.select(text, history)
            self.assertEqual(parents, {"空调"})
            self.assertNotIn("room_overview", names)
        for topic in ("今天的新闻", "客厅的空调", "空调和挂灯", "你好", "明天天气如何"):
            with self.assertRaises(Invalid):
                self.select("帮我关掉它", history + "\n用户：" + topic)

    def test_one_native_tool_only_when_offered(self):
        for text, expected in (("明天会下雨吗", "get_weather"), ("现在几点了", "get_current_time"),
                               ("现在几点钟了", "get_current_time"), ("这周出门穿什么", "get_weather")):
            _, names, parents = self.select(text)
            self.assertEqual(names, {expected})
            self.assertFalse(parents)
            _, tools, _ = planner.prepare(self.cat, [], "", text)
            self.assertNotIn(expected, {item["function"]["name"] for item in tools})


class WebSearchTests(Fixtures, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(DIALOGUE, {"web_fast": False}))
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
            _, tools, _ = planner.prepare(catalog(), [], "", "查一下今天的新闻")
            router = Router({"path": "/test", "deepseek_key": "mock"}, self.transport())
            with self.assertRaises(Invalid):
                await router.turn({"messages": [{"role": "user", "content": "查一下今天的新闻"}]})
            self.assertFalse(self.search_requests)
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

    async def test_web_followup_cannot_write_to_home(self):
        self.final = {"tool_calls": [{"function": {"name": "room_plan", "arguments":
            json.dumps({"actions": [{"device": "lamp", "op": "off"}]})}}]}
        router = Router({"path": "/test", "deepseek_key": "mock"}, self.transport())
        with patch.object(router, "run_plan") as execute, self.assertRaisesRegex(Invalid, "没有开放"):
            await router.turn({"messages": [{"role": "user", "content": "帮我联网查一下灯的价格"}]})
        execute.assert_not_awaited()
        self.assertEqual(len(self.search_requests), 1)

    async def test_three_rounds_reuse_identical_results(self):
        router = Router({"path": "/test", "deepseek_key": "mock"}, self.transport())
        variant = {"tool_calls": [{"id": "call_2", "type": "function",
                   "function": {"name": "web_search", "arguments": '{"query":" 今天 科技 新闻 "}'}}]}
        with patch.object(router, "llm", side_effect=[self.first, variant, self.first, self.final]):
            answer = await router.turn({"messages": [{"role": "user", "content": "今天的新闻"}]})
        self.assertEqual(len(self.search_requests), 1)
        self.assertIn("科技新闻", answer["choices"][0]["message"]["content"])

    async def test_web_deadline_releases_lock(self):
        import asyncio
        app = make_app({"path": "/test", "token": "test", "deepseek_key": "mock"}, self.transport())
        async def slow(*args):
            await asyncio.sleep(2)
        with patch.object(app.state.router, "llm", side_effect=slow), patch.dict(DIALOGUE, {"web_timeout_seconds": 0.01}):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mock") as client:
                response = await client.post("/v1/chat/completions", headers={"Authorization":"Bearer test"},
                    json={"messages": [{"role":"user", "content":"查一下今天的新闻"}]})
                self.assertIn("超时", response.json()["choices"][0]["message"]["content"])
                self.assertFalse(app.state.router.lock.locked())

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
