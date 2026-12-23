from tests.fixtures import Fixtures
from tests import test_router as base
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
        for s in ["不用了。", "没事了。", "再见", "先这样吧", "不用了，谢谢。", "小爱同学，结束对话。", "算了"]:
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
        await self.req("最近对话历史：\n用户：帮我准备睡觉\n助手：" + reply['content'] + "\n当前用户：确认执行。")
        self.assertEqual(len(self.calls), 2)

    async def test_no_false_stop(self):
        self.proposal = None
        for s in ["最近对话历史：\n用户：不用了\n助手：好的。\n当前用户：你好", "不用了是什么意思？", "怎么说再见"]:
            self.assertEqual((await self.req(s))['content'], '你好。')
        self.assertFalse(self.calls)

    async def test_clear(self):
        await self.req('帮我准备睡觉')
        await self.req('不用了。')
        self.assertIsNone(self.app.state.router.pending)
        self.assertFalse(self.calls)
