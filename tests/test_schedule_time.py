"""仅使用固定时钟，测试定时口令的时间和动作拆分。"""
from datetime import datetime, timedelta
import unittest
from zoneinfo import ZoneInfo

from agent.schedule_time import parse_time
from configuration import Invalid


class ScheduleTimeTests(unittest.TestCase):
    now = datetime(2026, 12, 26, 9, 10, 20, tzinfo=ZoneInfo("Asia/Shanghai"))

    def test_one_time(self):
        for phrase, expected in [
            ("在早上八点", (27, 8, 0)), ("下午8点", (26, 20, 0)),
            ("０８：００", (27, 8, 0)), ("今天10:30", (26, 10, 30)),
            ("明天下午两点一刻", (27, 14, 15)), ("后天上午八点半", (28, 8, 30)),
            ("明早八时零五分", (27, 8, 5)), ("今晚九点三刻", (26, 21, 45)),
            ("二十三点五十分", (26, 23, 50)), ("明天八点钟", (27, 8, 0)),
            ("下周一20:15", (28, 20, 15)), ("星期日中午十二点", (27, 12, 0)),
            ("下个星期一晚上八点", (28, 20, 0)),
            ("九点十分", (27, 9, 10)),
        ]:
            with self.subTest(phrase=phrase):
                when, action = parse_time(phrase + "打开空调", self.now)
                day, hour, minute = expected
                self.assertEqual(when.at, self.now.replace(day=day, hour=hour, minute=minute, second=0))
                self.assertEqual(when.weekdays, ())
                self.assertEqual(action, "打开空调")
                self.assertEqual(when.label, f"12月{day}日{hour:02}:{minute:02}")

    def test_relative_time(self):
        for phrase, seconds in [
            ("半小时后", 1800), ("再过一个半小时", 5400), ("过十分钟", 600),
            ("30秒后", 30), ("过一刻钟", 900), ("两小时以后", 7200),
            ("延时10分钟", 600), ("过半个小时", 1800), ("十分钟之后", 600),
            ("半个钟后", 1800),
        ]:
            with self.subTest(phrase=phrase):
                when, action = parse_time(f"把风扇在{phrase}关闭", self.now)
                self.assertEqual(when.at, self.now + timedelta(seconds=seconds))
                self.assertEqual(when.weekdays, ())
                self.assertEqual(action, "把风扇关闭")
        last = self.now.replace(day=31, hour=23, minute=59, microsecond=10000)
        when, _ = parse_time("一分钟后关灯", last)
        self.assertEqual(when.at.year, last.year + 1)
        self.assertEqual(when.label, "1月1日00:00:21")

    def test_delays_require_whole_seconds(self):
        for phrase in ("30秒后关灯", "半分钟后关灯"):
            when, action = parse_time(phrase, self.now)
            self.assertEqual(when.at, self.now + timedelta(seconds=30))
            self.assertEqual(action, "关灯")
        with self.assertRaises(Invalid):
            parse_time("半秒后关灯", self.now)

    def test_recurring_time(self):
        for phrase, days, date, label in [
            ("每天早上八点", tuple(range(7)), 27, "每天08:00"),
            ("每个工作日八点", tuple(range(5)), 28, "周一至周五08:00"),
            ("每周一到周五早上八点", tuple(range(5)), 28, "周一至周五08:00"),
            ("每个周一至周五八点", tuple(range(5)), 28, "周一至周五08:00"),
            ("周末20:30", (5, 6), 26, "每周末20:30"),
            ("每周一三五八点", (0, 2, 4), 28, "每周一、三、五08:00"),
            ("每周一、三、五10点", (0, 2, 4), 28, "每周一、三、五10:00"),
            ("每周一20:30", (0,), 28, "每周一20:30"),
            ("每周一二十点", (0,), 28, "每周一20:00"),
            ("每周一和周五下午4点", (0, 4), 28, "每周一、五16:00"),
            ("每周六8点", (5,), 2, "每周六08:00"),
        ]:
            with self.subTest(phrase=phrase):
                when, action = parse_time(phrase, self.now)
                self.assertEqual(when.weekdays, days)
                self.assertEqual(when.at.day, date)
                self.assertIs(when.at.tzinfo, self.now.tzinfo)
                self.assertEqual(when.label, label)
                self.assertEqual(action, "")

    def test_keep_original_device_arguments(self):
        for phrase, expected in [
            ("请在早上八点，把空调调到二十六点五度。", "请把空调调到二十六点五度"),
            ("打开空调，早上八点", "打开空调"),
            ("明天早上八点把灯调高一点", "把灯调高一点"),
            ("8点钟，空调调到26.5度", "空调调到26.5度"),
            ("定时在08:00关闭风扇", "关闭风扇"),
            ("设置一个定时任务，八点打开空调", "打开空调"),
            ("给我定一个八点开空调的任务", "给我开空调"),
            ("八点把挂灯亮度调到百分之五十", "把挂灯亮度调到百分之五十"),
            ("明晚八点把空调开到26度", "把空调开到26度"),
            ("空调设置二十六度半明早八点", "空调设置二十六度半"),
        ]:
            with self.subTest(phrase=phrase):
                self.assertEqual(parse_time(phrase, self.now)[1], expected)

    def test_invalid_or_ambiguous(self):
        for phrase in [
            "今天八点打开空调", "今天09:10:20关灯", "八点打开空调，九点关闭", "现在打开空调半小时后关闭",
            "开灯十分钟后关灯", "八点之后开灯", "8点左右开灯", "24:00开灯", "25点开灯", "08:60关灯",
            "8点六十分开灯", "08:00:60关灯", "下午开灯", "后天关灯", "过几分钟开灯", "待会关灯",
            "每个周末打开空调", "开空调一小时", "开空调到八点", "把灯调高一点", "空调二十六点五度",
            "明天后天八点开灯", "每天明早八点开灯", "0秒后开灯", "过零分钟关灯", "每隔半小时关灯",
            "8:00-9:00开空调", "明早8点或9点开灯", "八点开空调，十分钟后关灯", "明天半小时后关灯",
            "晚一点打开空调", "早一点打开空调", "下周末八点关灯", "本周末早上八点关灯", "晚上两点开灯",
            "明天8:30 PM打开空调", "每月八点关灯", "过八点半开灯", "明天开空调半小时后关掉",
        ]:
            with self.subTest(phrase=phrase), self.assertRaises(Invalid):
                parse_time(phrase, self.now)
        with self.assertRaises(Invalid):
            parse_time("八点开灯", self.now.replace(tzinfo=None))


if __name__ == "__main__":
    unittest.main()
