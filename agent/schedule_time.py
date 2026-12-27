"""只解析明确、可复述的时间。所有计算都使用传入的 HA 本地时钟。"""
from dataclasses import dataclass
from datetime import datetime, timedelta
import math
import re
import unicodedata

from agent.intents import MEASUREMENT, SMALL_CHANGE, has_schedule, number
from configuration import Invalid


WEEK = "一二三四五六日"
DAILY = tuple(range(7))
WORKDAYS = DAILY[:5]
WEEKEND = DAILY[5:]
INVALID_TIME = "时间不明确，请一次只说一个时间，例如明早八点或十分钟后。"


@dataclass(frozen=True)
class When:
    at: datetime
    weekdays: tuple[int, ...] = ()

    @property
    def label(self):
        if not self.weekdays:
            prefix = f"{self.at.month}月{self.at.day}日"
        elif self.weekdays == DAILY:
            prefix = "每天"
        elif self.weekdays == WORKDAYS:
            prefix = "周一至周五"
        elif self.weekdays == WEEKEND:
            prefix = "每周末"
        else:
            prefix = "每周" + "、".join(WEEK[day] for day in self.weekdays)
        return prefix + self.at.strftime("%H:%M:%S" if self.at.second else "%H:%M")


NUM = r"[0-9零〇一二两三四五六七八九十百幺]{1,3}"
DAY = r"[一二三四五六日天1-7]"
NEXT_DAY = rf"(?:[、,和及](?:星期|周|礼拜)?{DAY}|(?:星期|周|礼拜){DAY}|[一二三四五六日天](?!十))"
WEEKLY = rf"每个?(?:周|星期|礼拜){DAY}{NEXT_DAY}{{0,6}}"
DATE = (rf"今天|明天|明日|后天|每天|每日|(?:每个?)?工作日|(?:每个?)?周末|"
        rf"(?:每个?)?(?:周|星期)一[至到-](?:周|星期)?五|{WEEKLY}|(?:下个?|本|这个?)?(?:周|星期|礼拜){DAY}")
PERIOD = r"凌晨|清晨|早晨|早上|上午|中午|下午|傍晚|晚上|夜里|早|晚"
CLOCK = re.compile(
    rf"(?P<date>{DATE})?(?P<period>{PERIOD})?"
    rf"(?P<hour>{NUM})(?::(?P<minute>\d{{2}})(?::(?P<second>\d{{2}}))?"
    rf"|[点时]钟?(?P<part>半|一刻|三刻|{NUM}分?)?整?)"
)
DURATION = re.compile(
    rf"(?P<lead>再过|过|等|延迟|延时|倒计时)?"
    rf"(?P<amount>{NUM}个?半?|半个?)(?P<unit>小时|钟头?|分钟|分|秒钟?|刻钟)"
    rf"(?P<after>之后|以后|后)?"
)


def integer(raw):
    return int(number(raw.replace("〇", "零").replace("幺", "一")))


def delay(match, now):
    raw = match["amount"].replace("个", "")
    amount = integer(raw.rstrip("半") or "0") + (0.5 if raw.endswith("半") else 0)
    unit = match["unit"]
    scale = {"小时": 3600, "钟头": 3600, "钟": 3600, "分钟": 60, "分": 60, "秒钟": 1, "秒": 1, "刻钟": 900}[unit]
    if unit == "钟" and "个" not in match["amount"]:
        raise Invalid(INVALID_TIME)
    seconds = scale * amount
    if seconds <= 0 or seconds != int(seconds) or (unit == "刻钟" and amount not in (1, 2, 3)):
        raise Invalid(INVALID_TIME)
    return When(datetime.fromtimestamp(math.ceil(now.timestamp() + seconds), now.tzinfo))


def hour24(raw, period):
    hour = integer(raw)
    if not 0 <= hour < 24:
        raise Invalid(INVALID_TIME)
    if period in ("下午", "晚上", "晚", "傍晚", "夜里"):
        if hour == 0 or (period != "下午" and (hour <= 4 or 12 <= hour <= 16)):
            raise Invalid(INVALID_TIME)
        return hour + 12 if hour < 12 else hour
    if period == "中午":
        if hour in (1, 2):
            return hour + 12
        if not 11 <= hour <= 14:
            raise Invalid(INVALID_TIME)
    elif period == "凌晨" and hour == 12:
        return 0
    elif period and hour >= 12:
        raise Invalid(INVALID_TIME)
    return hour


def day_options(date, now):
    if not date:
        return (), (0, 1)
    if date in ("今天", "明天", "明日", "后天"):
        return (), ({"今天": 0, "明天": 1, "明日": 1, "后天": 2}[date],)
    if date in ("每天", "每日"):
        repeat = DAILY
    elif date.endswith("工作日") or re.search("[至到-]", date):
        repeat = WORKDAYS
    elif date.endswith("周末"):
        repeat = WEEKEND
    else:
        days = date.translate(str.maketrans("1234567天", WEEK + "日"))
        repeat = tuple(sorted({WEEK.index(char) for char in days if char in WEEK}))
        if not date.startswith("每"):
            offset = repeat[0] - now.weekday()
            if date.startswith("下"):
                return (), (offset + 7,)
            if date.startswith(("本", "这")):
                return (), (offset,)
            return (), (offset % 7, offset % 7 + 7)
    return repeat, [offset for offset in range(8) if (now.weekday() + offset) % 7 in repeat]


def clock(match, now):
    hour = hour24(match["hour"], match["period"])
    part = match["part"] or match["minute"] or "0"
    fractions = {"半": 30, "一刻": 15, "三刻": 45}
    minute = fractions[part] if part in fractions else integer(part.rstrip("分"))
    second = int(match["second"] or 0)
    if minute >= 60 or second >= 60:
        raise Invalid(INVALID_TIME)
    weekdays, offsets = day_options(match["date"], now)
    for offset in offsets:
        candidate = (now + timedelta(days=offset)).replace(hour=hour, minute=minute, second=second, microsecond=0)
        if candidate.timestamp() > now.timestamp():
            if candidate.utcoffset() != candidate.replace(fold=1).utcoffset():
                raise Invalid("这个时间遇到时区切换，请换一个时间。")
            return When(candidate, weekdays)
    raise Invalid("指定时间已过，请换一个将来的时间。")


def parse_time(text: str, now: datetime) -> tuple[When, str]:
    """返回下次执行时间和原始动作。缺少时间或有多个时间时绝不猜测。"""
    if now.utcoffset() is None:
        raise Invalid("请先确认本地时区。")
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).strip(",。.!！")
    text = re.sub(r"([明今每])([早晚])", r"\1天\2", text)
    masked = MEASUREMENT.sub(lambda match: "_" * len(match[0]), text)
    masked = SMALL_CHANGE.sub(lambda match: "_" * len(match[0]), masked)
    matches = list(CLOCK.finditer(masked))
    matches.extend(part for part in DURATION.finditer(masked) if part["lead"] or part["after"])
    if len(matches) != 1:
        raise Invalid(INVALID_TIME)
    match = matches[0]
    before, after = text[:match.start()], text[match.end():]
    if (re.search(r"现在|马上|立即|立刻|大约|大概|差不多|至少|最多|提前|等我|到达|[早晚]一点|每个?[年月]", text)
            or re.search(r"[0-9零〇一二两三四五六七八九十百幺:.至到过等/-]$|(?<!度)半$|[下本这]个?$", before)
            or re.search(r"(?:am|pm)$", before, re.I) or re.match(r"am|pm", after, re.I)
            or re.match(r"[0-9:分秒半刻钟前后至到多余左右点]|以后|之前|之后|以前|开始|为止|上下", after)):
        raise Invalid(INVALID_TIME)
    before = re.sub(r"(?:设置|设定|安排|创建|添加|定|设)?(?:一个|个)?(?:定时任务|定时|任务|预约)?[,在于]*$", "", before)
    after = re.sub(r"^,?(?:准时|按时|的时候|定时|时|再)?", "", after)
    after = re.sub(r"的(?:定时)?任务$", "", after)
    if re.search(r"开|关|调到|调成|启动|停止", before) and re.search(r"开|关|调到|调成|启动|停止", after):
        raise Invalid(INVALID_TIME)
    action = (before + after).strip(",")
    if has_schedule(action.replace("百分之", "")):
        raise Invalid(INVALID_TIME)
    when = delay(match, now) if match.re is DURATION else clock(match, now)
    return when, action
