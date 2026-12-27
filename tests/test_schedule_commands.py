"""管理命令只对合成任务列表做纯筛选。"""
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo
import unittest

from agent.schedule_commands import classify, select
from agent.schedule_time import DAILY, When
from configuration import Invalid
from tests.fixtures import Fixtures
from tools.discovery import catalog


class CommandTests(Fixtures, unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 26, 7, tzinfo=ZoneInfo("Asia/Shanghai"))
        self.cat = catalog()
        def task(number, parent, op, hour=8, day=26, days=()):
            when = When(self.now.replace(day=day, hour=hour), days)
            label = ("打开" if op == "on" else "关闭") + parent
            return SimpleNamespace(id=number, parent=parent, when=when, label=label, actions=[dict(op=op)])
        self.tasks = [
            task(11, "空调", "on"), task(1, "挂灯", "off", days=DAILY),
            task(3, "空调", "off", hour=20, days=DAILY),
            task(18, "空调", "on", hour=9, day=27),
            task(24, "热水器插座", "on", day=28, days=(0, 2, 4)),
        ]

    def matches(self, text, operation="cancel"):
        kind, selector = classify(text)
        self.assertEqual(kind, operation)
        return [task.id for task in select(selector, self.tasks, self.now, self.cat)]

    def test_listing(self):
        for text in ("有哪些定时任务", "目前有几个定时任务？", "查一下现在有哪些定时任务", "定时任务列表",
                     "我的定时任务", "请告诉我有哪些定时任务", "读一下我的定时任务"):
            with self.subTest(text=text):
                self.assertEqual(self.matches(text, "list"), [11, 1, 3, 18, 24])
        self.assertEqual(self.matches("查看空调的定时任务", "list"), [11, 3, 18])
        self.assertEqual(self.matches("小爱同学，灯有哪些定时任务？", "list"), [1])
        self.assertEqual(self.matches("看看明天的定时任务", "list"), [18])

    def test_numbers_and_positions(self):
        for text in ("取消1号任务", "取消定时任务一", "请把一号定时任务取消掉", "取消任务编号１", "删除第二个定时任务"):
            with self.subTest(text=text):
                self.assertEqual(self.matches(text), [1])
        self.assertEqual(self.matches("取消第一个定时任务"), [11])
        self.assertEqual(self.matches("取消十一号定时任务"), [11])
        self.assertEqual(self.matches("取消第二十四号任务"), [24])
        self.assertEqual(self.matches("撤销八十八号任务"), [])
        self.assertEqual(self.matches("取消第零个定时任务"), [])

    def test_action_target_date_and_time_match_together(self):
        checks = [
            ("取消空调的定时任务", [11, 3, 18]),
            ("取消早上八点打开空调的定时任务", [11]),
            ("取消早上八点把空调打开的定时任务", [11]),
            ("取消早上八点关闭空调的定时任务", []),
            ("取消每天八点的定时任务", [1]),
            ("取消每天晚上8点关空调的任务", [3]),
            ("取消明早九点打开空调的定时任务", [18]),
            ("取消明早八点打开空调的定时任务", []),
            ("取消明天早上八点关灯的任务", []),
            ("取消每周一三五08:00开热水器的定时任务", [24]),
            ("取消每天8:30的任务", []),
            ("取消定时开空调", [11, 18]),
            ("取消定时空调调至26度", []),
        ]
        for text, expected in checks:
            with self.subTest(text=text):
                self.assertEqual(self.matches(text), expected)

    def test_only_explicit_all_is_global(self):
        for text in ("取消所有定时任务", "取消全部的定时任务", "帮我把所有定时任务都取消了"):
            self.assertEqual(classify(text), ("cancel", "全部"))
        for text in ("取消定时任务", "取消我的定时任务", "不要取消空调的定时任务", "删除所有预约",
                     "取消1号定时任务？", "能否删除所有定时任务", "取消任务吗", "取消任务还是取消所有任务"):
            with self.subTest(text=text), self.assertRaises(Invalid):
                classify(text)

    def test_unknown_or_compound_filters_never_broaden(self):
        for text in ("取消台灯的定时任务", "取消一号和三号定时任务", "取消空调和灯的定时任务",
                     "取消早八点或晚八点开空调的定时任务", "删除八点半的空调定时任务",
                     "取消空调制热二十六度的定时任务", "取消空调的其他任务", "取消八点的神秘定时任务"):
            with self.subTest(text=text):
                try:
                    self.assertFalse(self.matches(text))
                except Invalid:
                    pass

    def test_creation_and_other_commands(self):
        for text in ("设置一个定时任务，八点打开空调", "明天十点开灯", "请定时关闭风扇", "现在开空调",
                     "定时八点打开空调", "都有哪些设备", "取消", "取消操作", "确认执行"):
            self.assertIsNone(classify(text), text)
