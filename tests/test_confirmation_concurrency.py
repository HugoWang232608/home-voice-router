"""联网问答和新的语音确认交错时，旧回答不能改变待确认计划。"""
import asyncio
import unittest
from unittest.mock import patch

from tests import test_voice
from tests.fixtures import Fixtures


class ConfirmationConcurrency(Fixtures, unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_voice.Voice.asyncSetUp
    asyncTearDown = test_voice.Voice.asyncTearDown
    mock = test_voice.Voice.mock
    req = test_voice.Voice.req

    async def test_busy_and_late_search_preserve_new_speaker_confirmation(self):
        self.proposal = [{"device": "lamp", "op": "off"}]
        router = self.app.state.router
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_search(*args):
            started.set()
            await release.wait()
            return {"content": "上一轮联网回答。"}

        with patch.object(router, "web_reply", side_effect=slow_search) as search:
            first = asyncio.create_task(self.req("今天有什么科技新闻"))
            try:
                async with asyncio.timeout(2):
                    await started.wait()
                    question = {"role": "user", "content": "帮我准备睡觉"}
                    prompt = await self.req([question])
                    self.assertIn("确认执行", prompt["content"])
                    pending = router.pending
                    self.assertTrue(pending.needs_history)
                    busy = await self.client.post(
                        "/v1/chat/completions", headers={"Authorization": "Bearer abc"},
                        json={"messages": [{"role": "user", "content": "今天有什么体育新闻"}]})
                    self.assertEqual(busy.status_code, 429)
                    self.assertIs(router.pending, pending)
                    self.assertFalse(self.calls)
                    self.assertFalse(first.done())
            finally:
                release.set()
                answer = await first
            search.assert_awaited_once()
        self.assertEqual(answer["content"], "上一轮联网回答。")
        self.assertIs(router.pending, pending)
        self.assertFalse(self.calls)

        confirm = [question, prompt, {"role": "user", "content": "确认执行"}]
        self.assertIn("挂灯已关闭", (await self.req(confirm))["content"])
        self.assertIsNone(router.pending)
        self.assertIn("没有待确认", (await self.req(confirm))["content"])
        self.assertEqual([call["name"] for call in self.calls], ["ha_call_service", "ha_get_state"])
