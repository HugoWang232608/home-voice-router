from tests.fixtures import Fixtures
from tests import test_router as base
from configuration import DIALOGUE
from unittest.mock import patch
import unittest, json


class Voice(Fixtures, unittest.IsolatedAsyncioTestCase):
    asyncSetUp = base.FlowTests.asyncSetUp
    asyncTearDown = base.FlowTests.asyncTearDown
    mock = base.FlowTests.mock

    async def req(self, msgs):
        if isinstance(msgs, str): msgs = [{"role": "user", "content": msgs}]
        r = await self.client.post('/v1/chat/completions', headers={'Authorization': 'Bearer abc'}, json={"messages": msgs, "tools": [{"type": "function", "function": {"name": "end_conversation", "parameters": {}}}]})
        self.assertEqual(r.status_code, 200)
        return r.json()['choices'][0]['message']

    async def test_stop(self):
        for s in ["不用了。", "没事了。", "没事啦。", "好的，没事啦。", "再见", "先这样吧",
                  "不用了，谢谢。", "小爱同学，结束对话。", "算了"]:
            user = {"role": "user", "content": "最近对话历史：\n用户：关灯\n助手：关好了\n当前用户：" + s}
            m = await self.req([user])
            tool = m['tool_calls'][0]
            self.assertEqual(tool['function']['name'], 'end_conversation')
            self.assertEqual(json.loads(tool['function']['arguments']), {"reason": "explicit_stop"})
            reply = await self.req([user, m, {"role": "tool", "tool_call_id": tool['id'], "content": '{"should_end":true}'}])
            self.assertEqual(reply['content'], "好的。")
        self.assertEqual((self.calls, self.cloud), ([], []))

    async def test_newsession(self):
        await self.req('帮我准备睡觉')
        self.assertIsNotNone(self.app.state.router.pending)
        self.assertIn("没有待确认", (await self.req("确认执行"))['content'])
        self.assertFalse(self.calls)

    async def test_confirm(self):
        reply = await self.req("帮我准备睡觉")
        self.assertIn("确认执行", reply['content'])
        self.assertFalse(self.calls)
        await self.req("最近对话历史：\n用户：帮我准备睡觉\n助手：" + reply['content'] + "\n当前用户：确认执行。")
        self.assertEqual([call["name"] for call in self.calls], ["ha_call_service", "ha_get_state"] * 2)

    async def test_no_pending(self):
        self.assertIn("没有待确认", (await self.req("确认执行"))["content"])
        self.assertFalse(self.calls)
        self.assertFalse(self.cloud)

    async def test_standard_history_must_match_last_confirmation(self):
        question = {"role": "user", "content": "帮我准备睡觉"}
        confirm = {"role": "user", "content": "确认执行"}
        first = await self.req([question])
        self.assertIn("确认执行", first["content"])
        result = await self.req([question, {"role": "assistant", "content": "别的回复"}, confirm])
        self.assertIn("没有待确认", result["content"])
        self.assertFalse(self.calls)
        prompt = await self.req([question])
        result = await self.req([question, prompt, confirm])
        self.assertIn("挂灯已关闭", result["content"])
        self.assertEqual([call["name"] for call in self.calls], ["ha_call_service", "ha_get_state"] * 2)

    @patch.dict(DIALOGUE, confirm_writes=False)
    async def test_speaker_immediate_plan(self):
        reply = await self.req("帮我准备睡觉")
        self.assertIn("挂灯已关闭", reply["content"])
        self.assertIn("风扇已关闭", reply["content"])
        self.assertEqual([call["name"] for call in self.calls], ["ha_call_service", "ha_get_state"] * 2)
        await self.req("最近对话历史：\n用户：帮我准备睡觉\n助手：" + reply['content'] + "\n当前用户：确认执行。")
        self.assertEqual(len(self.calls), 4)
        result = await self.req("不用了。")
        self.assertEqual(result["tool_calls"][0]["function"]["name"], "end_conversation")
        self.assertEqual(len(self.calls), 4)

    async def test_no_false_stop(self):
        self.proposal = None
        for s in ["最近对话历史：\n用户：不用了\n助手：好的。\n当前用户：你好", "不用了是什么意思？", "怎么说再见",
                  "没事啦是什么意思？", "没事啦，讲个笑话", "最近对话历史：\n用户：没事啦。\n助手：好的。\n当前用户：你好"]:
            self.assertEqual((await self.req(s))['content'], '你好。')
        self.assertFalse(self.calls)

    async def test_clear(self):
        await self.req('帮我准备睡觉')
        await self.req('不用了。')
        self.assertIsNone(self.app.state.router.pending)
        self.assertFalse(self.calls)
