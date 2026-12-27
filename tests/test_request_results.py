"""本地请求与联网问答互不占用，计时日志记录真实结果，不记录对话内容。"""
import asyncio
from contextlib import redirect_stdout
from io import StringIO
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from configuration import IDS
from main import make_app
from tests.fixtures import Fixtures
from tools.mcp import Failure, MCP


NEWS = "今天有什么科技新闻"


class RequestResults(Fixtures, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.log = self.enterContext(redirect_stdout(StringIO()))
        self.search = AsyncMock(return_value=httpx.Response(200, json={"results": [{"title": "演示资料"}]}))
        self.reply = {"content": "本轮演示回复。"}

        async def upstream(request):
            self.assertEqual(request.url.host, "api.deepseek.com")
            if request.url.path.endswith("/tools/search"):
                return await self.search()
            self.assertEqual(request.url.path, "/chat/completions")
            return httpx.Response(200, json={"choices": [{"message": self.reply}]})

        app = make_app(dict(path="/mock", token="test", deepseek_key="fake-key"), httpx.MockTransport(upstream))
        self.router = app.state.router
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://mock", headers={"Authorization": "Bearer test"}))
        self.write = self.enterContext(patch.object(MCP, "write", new_callable=AsyncMock))
        self.read = self.enterContext(patch.object(MCP, "call", new_callable=AsyncMock))
        self.read.return_value = {"entity_id": IDS["lamp"], "state": "off"}

    async def ask(self, text, status=200):
        response = await self.client.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": text}]})
        self.assertEqual(response.status_code, status)
        if status == 200:
            return response.json()["choices"][0]["message"]["content"]
        return response.json()["error"]

    def rows(self):
        lines = [s for s in self.log.getvalue().splitlines() if "ROUTER_TIMING " in s]
        for s in lines:
            for private in ("挂灯", NEWS, "演示资料", "演示回复", "fake-key", *IDS.values()):
                self.assertNotIn(private, s)
        return [dict(item.split("=") for item in line.split()[3:]) for line in lines]

    def outcome(self, name, stage=None):
        row = self.rows()[-1]
        self.assertEqual(row.get("outcome"), name, row)
        self.assertEqual(row.get("stage"), stage)
        return row

    async def test_direct_errors_and_empty_results(self):
        for result, expected in [(httpx.ReadTimeout("mock"), "timeout"),
                                 (httpx.Response(503), "unavailable"),
                                 (httpx.Response(200, json={"results": []}), "empty")]:
            self.search.side_effect = [result]
            await self.ask(NEWS)
            row = self.outcome(expected, "search")
            self.assertEqual((row["search_calls"], row["model_calls"]), ("1", "0"))
        self.write.assert_not_awaited()

    async def test_cached_answer_counts_no_new_calls(self):
        await self.ask(NEWS)
        row = self.outcome("ok")
        self.assertEqual((row["path"], row["search_calls"], row["model_calls"]), ("direct", "1", "1"))
        await self.ask(NEWS)
        row = self.outcome("ok")
        self.assertEqual((row["path"], row["search_calls"], row["model_calls"]), ("cache", "0", "0"))

    async def test_verified_unconfirmed_and_unavailable(self):
        self.assertIn("已关闭", await self.ask("关灯"))
        self.outcome("verified")
        self.read.side_effect = Failure
        with patch("tools.control.asyncio.sleep", new_callable=AsyncMock):
            self.assertIn("未确认", await self.ask("关灯"))
        self.outcome("unconfirmed", "readback")
        self.assertIn("查不到", await self.ask("空调开了吗"))
        self.outcome("unavailable", "read")
        self.write.side_effect = httpx.ReadTimeout("mock")
        await self.ask("关灯")
        self.outcome("unconfirmed", "write")
        self.assertEqual(self.write.await_count, 3)

    async def test_non_fast_search_failure_survives_model_reply(self):
        with patch.object(self.router, "llm", side_effect=[
            {"tool_calls": [{"id": "a", "function": {"name": "web_search", "arguments": '{"query":"消息"}'}}]},
            {"content": "暂时无法联网。"}]):
            self.search.return_value = httpx.Response(503)
            await self.ask("联网查一下昨天的行业消息")
        self.outcome("unavailable", "search")

    async def test_slow_web_does_not_block_control(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow():
            entered.set()
            await release.wait()
            return httpx.Response(200, json={"results": [{"title": "演示资料"}]})

        self.search.side_effect = slow
        task = asyncio.create_task(self.ask(NEWS))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            async with asyncio.timeout(1):
                self.assertIn("已关闭", await self.ask("关灯"))
                self.outcome("verified")
                self.assertEqual(await self.ask(NEWS, 429), "Busy")
                self.outcome("busy", "admission")
            self.assertFalse(task.done())
        finally:
            release.set()
            answer = await task
        self.assertIn("演示回复", answer)
        self.outcome("ok")
        self.assertEqual(self.rows()[-1]["ha_ms"], "0")
        self.assertEqual(self.search.await_count, 1)
        self.write.assert_awaited_once()

    async def test_cancelled_search_releases_both_slots(self):
        entered = asyncio.Event()

        async def blocked():
            entered.set()
            await asyncio.Event().wait()

        self.search.side_effect = blocked
        task = asyncio.create_task(self.ask(NEWS))
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.outcome("cancelled")
        self.search.side_effect = None
        self.assertIn("演示回复", await self.ask(NEWS))
        self.assertIn("已关闭", await self.ask("关灯"))

    async def test_outer_deadline_during_write_or_readback_never_reports_safe_retry(self):
        from agent.timing import trace
        for mock, stage in ((self.write, "write"), (self.read, "readback")):
            with self.subTest(stage=stage):
                entered = asyncio.Event()

                async def blocked(*args):
                    entered.set()
                    await asyncio.Event().wait()

                mock.side_effect = blocked
                self.write.reset_mock()
                with self.assertRaises(TimeoutError), trace():
                    async with asyncio.timeout(None) as deadline:
                        task = asyncio.create_task(self.router.turn({"messages": [{"role": "user", "content": "关灯"}]}))
                        try:
                            await asyncio.wait_for(entered.wait(), 1)
                            deadline.reschedule(asyncio.get_running_loop().time())
                            await task
                        finally:
                            task.cancel()
                row = self.outcome("unconfirmed", stage)
                self.assertEqual(row["status"], "TimeoutError")
                self.write.assert_awaited_once()
                mock.side_effect = None

    async def test_missing_sensors_do_not_call_model(self):
        self.read.side_effect = Failure
        with patch.object(self.router, "summarize") as summarize:
            answer = await self.ask("查一下房间气候")
            self.assertIn("查不到", answer)
            summarize.assert_not_awaited()
        self.outcome("unavailable", "read")

    async def test_partial_sensor_failure_retains_primary_cause(self):
        async def sensor(name, payload):
            if self.read.await_count == 1:
                raise Failure
            return {"entity_id": payload["entity_id"], "state": "52"}

        self.read.side_effect = sensor
        with patch("agent.planner.narrate", side_effect=httpx.ReadTimeout("mock")):
            self.assertIn("查不到", await self.ask("查一下房间气候"))
        self.outcome("partial", "read")

    async def test_partial_web_results_in_either_order(self):
        calls = [{"id": str(i), "function": {"name": "web_search", "arguments": '{"query":"topic%d"}' % i}}
                 for i in range(2)]
        for first_fails in (True, False):
            responses = [httpx.ReadTimeout("mock"), httpx.Response(200, json={"results": [{"title": "演示资料"}]})]
            self.search.side_effect = responses if first_fails else list(reversed(responses))
            with patch.object(self.router, "llm", side_effect=[{"tool_calls": calls}, {"content": "部分结果"}]):
                await self.ask("联网查一下昨天的行业消息")
            self.assertEqual(self.outcome("partial", "search")["search_calls"], "2")
