"""北京时间口令和路由边界，使用固定时钟与离线预览。"""
from datetime import datetime
import unittest
from unittest.mock import patch

from agent import local_time
from agent.preview import explain
from agent.router import Router
from agent.scheduler import ZONE
from tests.fixtures import Fixtures


class LocalTimeTests(Fixtures, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = self.enterContext(patch.object(local_time, "local_now"))
        self.clock.return_value = datetime(2028, 2, 29, 8, 5, 23, tzinfo=ZONE)

    async def test_local_answers_without_key_catalog_or_tools(self):
        router = Router({"path": "/unused"})
        self.enterContext(patch("tools.discovery.catalog", side_effect=AssertionError("HA prohibited")))
        self.enterContext(patch.object(router, "llm", side_effect=AssertionError("model prohibited")))
        for text, expected in (
            ("小爱同学，请问现在几点钟了呀？", "现在是8点零5分。"),
            ("给我报个时。", "现在是8点零5分。"),
            ("请报一下时。", "现在是8点零5分。"),
            ("这会儿几点啦？", "现在是8点零5分。"),
            ("北京现在几时几分？", "现在是8点零5分。"),
            ("帮我报个时间。", "现在是8点零5分。"),
            ("请问一下现在时间是几点？", "现在是8点零5分。"),
            ("你能告诉我现在几点了吗？", "现在是8点零5分。"),
            ("请告诉我北京时间。", "现在是8点零5分。"),
            ("现在是北京时间几点几分几秒", "现在是8点5分23秒。"),
            ("今天几号？", "今天是2月29日。"),
            ("今天是什么日期", "今天是2月29日。"),
            ("今天是几几年几月几日", "今天是2028年2月29日。"),
            ("今天礼拜几", "今天是星期二。"),
            ("周几", "今天是星期二。"),
            ("今天是几月几号，星期几？", "今天是2月29日，星期二。"),
            ("今天是几月几日、周几？", "今天是2月29日，星期二。"),
            ("告诉我今天的日期和星期", "今天是2月29日，星期二。"),
            ("现在的日期和时间", "今天是2月29日，现在是8点零5分。"),
            ("最近对话历史：\n用户：打开空调\n助手：已打开。\n当前用户：今天星期几，几号，现在几点了？",
             "今天是2月29日，星期二，现在是8点零5分。"),
        ):
            with self.subTest(text):
                self.clock.reset_mock()
                reply = await router.turn({"messages": [{"role": "user", "content": text}]})
                self.assertEqual(reply["choices"][0]["message"], {"role": "assistant", "content": expected})
                self.clock.assert_called_once_with()

    def test_beijing_midnight_and_sunday(self):
        self.assertEqual(ZONE.key, "Asia/Shanghai")
        self.clock.return_value = datetime(2028, 12, 31, 23, 59, tzinfo=ZONE)
        self.assertEqual(local_time.answer("日期星期几几点"), "今天是12月31日，星期日，现在是23点59分。")
        self.clock.return_value = datetime(2029, 1, 1, tzinfo=ZONE)
        self.assertEqual(local_time.answer("今天几号星期几几点"), "今天是1月1日，星期一，现在是0点整。")

    async def test_not_a_local_clock_request(self):
        for text in ("纽约现在几点了", "北京时间和东京时间相差几个小时", "那边几点了", "明天星期几",
                     "今天是星期三吗", "今天是什么节日", "今天农历几月几号", "下周三几号", "第二条是几点发布的",
                     "现在几点了，顺便看看天气", "不用报时", "几点开空调", "八点提醒我报时", "定时任务是几点",
                     "把空调调低一点", "现在是几点开灯的", "打开空调，然后报时", "记住今天的日期", "我说的是几点",
                     "最近对话历史：\n用户：现在几点了\n助手：八点。\n当前用户：明天天气怎么样"):
            with self.subTest(text):
                self.assertNotIn("本地报时", await explain(text))
        self.clock.assert_not_called()
