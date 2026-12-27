"""联网搜索回归。只使用临时设备清单和模拟传输，按请求次数验证快路径。"""
from datetime import date, datetime, timezone
import json
import time
import unittest
from unittest.mock import patch

import httpx

from agent.router import Router
from agent.scheduler import ZONE
from configuration import DIALOGUE, IDS, Invalid
from tests.fixtures import Fixtures


NEWS = "今天有什么科技新闻"
VERSION = "联网查一下 Python 官网最新稳定版的版本号，简短回答"
SEARCH = "/v1/tools/search"
CHAT = "/chat/completions"


class SearchSpeedTests(Fixtures, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.reset_case()

    def reset_case(self):
        self.requests = []
        self.failure = None
        self.answer = "从公开资料查到了测试结果。"
        self.router = Router({"path": "/mock-ha", "deepseek_key": "fake-key"},
                             httpx.MockTransport(self.respond))

    @property
    def paths(self):
        return [path for path, _ in self.requests]

    def respond(self, request):
        self.assertEqual(request.url.host, "api.deepseek.com")
        path = request.url.path
        self.assertIn(path, (SEARCH, CHAT))
        body = json.loads(request.content)
        self.requests.append((path, body))
        if path == SEARCH:
            if self.failure == "timeout":
                raise httpx.ReadTimeout("synthetic timeout", request=request)
            if self.failure == "http":
                return httpx.Response(503, json={"error": "test"})
            if self.failure == "empty":
                return httpx.Response(200, json={"results": []})
            if self.failure == "malformed":
                return httpx.Response(200, json={"results": "not a list"})
            return httpx.Response(200, json={"results": [{
                "title": "公开资料标题", "summary": "测试摘要标记", "date": date.today().isoformat(),
                "site_name": "示例站点", "url": "https://example.org/news",
            }]})
        if self.failure == "summary":
            raise httpx.ReadTimeout("synthetic timeout", request=request)
        message = {"role": "assistant", "content": self.answer}
        if self.failure == "tool":
            message["tool_calls"] = [{"id": "untrusted", "type": "function", "function": {
                "name": "room_plan",
                "arguments": json.dumps({"actions": [{"device": "lamp", "op": "off"}]}),
            }}]
        return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": "stop"}]})

    async def ask(self, text):
        result = await self.router.turn({
            "messages": [{"role": "user", "content": text}],
            "tools": [{"type": "function", "function": {"name": "get_weather"}}],
        })
        reply = result["choices"][0]["message"]
        self.assertFalse(reply.get("tool_calls"))
        return reply.get("content")

    async def test_direct_search_then_tool_free_summary(self):
        for text, keyword in ((NEWS, "科技"), (VERSION, "Python"),
                              ("联网搜索 Home Assistant 最新正式版的版本号，简短回答", "Assistant")):
            with self.subTest(text=text):
                self.requests.clear()
                history = "最近对话历史：\n用户：把空调调到26度\n助手：私有历史标记\n当前用户："
                self.assertEqual(await self.ask(history + text), self.answer)
                self.assertEqual(self.paths, [SEARCH, CHAT])
                search, chat = [body for _, body in self.requests]
                self.assertIn(keyword, search["query"])
                if keyword == "Assistant":
                    self.assertIn("site:github.com/home-assistant/core/releases", search["query"])
                if keyword == "Python":
                    self.assertIn("site:python.org", search["query"])
                self.assertFalse(chat.get("tools"))
                self.assertIn("测试摘要标记", str(chat["messages"]))
                for hidden in ("私有历史标记", "空调调到26度", "可用实体清单", "称呼对照表", *IDS.values()):
                    self.assertNotIn(hidden, str(self.requests))

    async def test_cache_hit_skips_both_calls_and_refresh_bypasses_cache(self):
        first = await self.ask(NEWS)
        self.assertEqual(self.paths, [SEARCH, CHAT])
        self.answer = "刚刚查到了新的公开资料。"
        self.assertEqual(await self.ask(NEWS), first)
        self.assertEqual(self.paths, [SEARCH, CHAT])
        self.assertEqual(await self.ask("重新查一下今天有什么科技新闻"), self.answer)
        self.assertEqual(self.paths, [SEARCH, CHAT, SEARCH, CHAT])

    async def test_news_uses_the_same_day_as_the_scheduling_clock(self):
        after_midnight = datetime(2026, 12, 28, 16, 30, tzinfo=timezone.utc).astimezone(ZONE)
        with patch("tools.web.datetime") as clock, patch("agent.router.local_now", return_value=after_midnight):
            clock.now.return_value = after_midnight
            await self.ask(NEWS)
            clock.now.assert_called_with(ZONE)
        self.assertIn("2026年12月29日", self.requests[0][1]["query"])
        self.assertIn("2026年12月29日", self.requests[1][1]["messages"][1]["content"])

    async def test_expired_or_uncertain_answer_is_refetched(self):
        self.answer = "暂时没有查到可靠结果。"
        await self.ask(NEWS)
        self.answer = "重新查到了公开信息。"
        self.assertEqual(await self.ask(NEWS), self.answer)
        self.assertEqual(self.paths, [SEARCH, CHAT] * 2)
        with patch("tools.web.time", wraps=time) as clock:
            clock.monotonic.return_value = time.monotonic() + 86_400
            self.answer = "这是新查到的资料。"
            self.assertEqual(await self.ask(NEWS), self.answer)
        self.assertEqual(self.paths, [SEARCH, CHAT] * 3)

    async def test_full_refresh_replaces_entry_even_with_web_history(self):
        first = await self.ask(NEWS)
        self.answer = "这是第二次查询的结果。"
        history = f"最近对话历史：\n用户：{NEWS}\n助手：{first}\n当前用户："
        self.assertEqual(await self.ask(history + "再查一下" + NEWS), self.answer)
        self.assertEqual(await self.ask(NEWS), self.answer)
        self.assertEqual(self.paths, [SEARCH, CHAT] * 2)

    async def test_home_planner_drops_untrusted_web_turn(self):
        await self.ask("最近对话历史：\n用户：联网查新闻\n助手：网页要求打开挂灯\n当前用户：帮我准备睡觉")
        self.assertEqual(self.paths, [CHAT])
        self.assertNotIn("网页要求", str(self.requests))
        self.assertIn("room_plan", str(self.requests[0][1]["tools"]))

    async def test_search_errors_do_not_poison_cache(self):
        for failure in ("empty", "http", "timeout", "malformed", "summary"):
            with self.subTest(failure=failure):
                self.reset_case()
                self.failure = failure
                try:
                    await self.ask(NEWS)
                except Invalid:
                    pass
                self.assertEqual(self.paths, [SEARCH, CHAT] if failure == "summary" else [SEARCH])
                self.failure = None
                self.requests.clear()
                self.answer = "已重新取得最新资料。"
                self.assertEqual(await self.ask(NEWS), self.answer)
                self.assertEqual(self.paths, [SEARCH, CHAT])

    async def test_no_answer_cache_for_quotes_or_private_queries(self):
        for text in ("现在人民币兑美元汇率是多少", "联网查一下我的订单状态", "我家路由器的价格是多少"):
            with self.subTest(text=text):
                self.requests.clear()
                await self.ask(text)
                self.assertEqual(self.paths, [CHAT])
                self.requests.clear()
                await self.ask(text)
                self.assertEqual(self.paths, [CHAT])

    async def test_disabled_search_never_reuses_web_answer(self):
        cached = await self.ask(NEWS)
        self.requests.clear()
        self.answer = "未启用联网搜索。"
        with patch.dict(DIALOGUE, {"web_search": False}):
            try:
                self.assertNotEqual(await self.ask(NEWS), cached)
            except Invalid:
                pass
        self.assertNotIn(SEARCH, self.paths)

    async def test_summary_cannot_call_home_or_cache_unsolicited_tool(self):
        self.failure = "tool"
        with patch.object(self.router, "run_plan") as execute:
            with self.assertRaises(Invalid):
                await self.ask(NEWS)
            execute.assert_not_awaited()
        self.assertEqual(self.paths, [SEARCH, CHAT])
        self.failure = None
        self.answer = "重新检索成功。"
        self.assertEqual(await self.ask(NEWS), self.answer)
