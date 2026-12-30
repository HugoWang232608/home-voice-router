"""只匹配没有异地上下文的本地逐日天气整句。"""
from datetime import datetime, timedelta
import math
import re

from configuration import INTENTS
from policy.validator import checked

DAY = re.compile(r"(?:请问|查一下|查下|看看|播报一下|告诉我)?(?:本地|这里)?(明天|后天)的?"
                 r"(?:本地|这里)?天气(?:预报|怎么样|如何|怎样|是什么样的)?[啊呢呀]?")


def request(text, history, cat):
    match = DAY.fullmatch(text)
    if not match or (history and re.search(r"天气|预报|下雨|下雪|气温", history)):
        return None
    device = INTENTS["sensor_queries"].get("天气预报", {}).get("device")
    matches = [k for k, e in cat.items() if e.parent == device and e.domain == "sensor" and e.name == "逐日预报"]
    if len(matches) == 1:
        return match[1], checked({"actions": [{"device": matches[0], "op": "status"}]}, cat)[0]


def describe(day, row, now):
    last = datetime.fromisoformat(row["last_updated"])
    if not timedelta(minutes=-5) <= now-last <= timedelta(hours=12):
        return None
    date = (now.date() + timedelta(days=1 if day == "明天" else 2)).isoformat()
    daily = row["attributes"]["daily"]
    matches = [x for x in daily if x.get("fxDate") == date]
    if len(matches) != 1:
        return None
    item = matches[0]
    low, high = item["tempMin"], item["tempMax"]
    if not all(type(t) in (float, int) and math.isfinite(t) for t in (low, high)) or not -100 <= low <= high <= 70:
        return None
    sky, evening = item["textDay"], item["textNight"]
    if not all(re.fullmatch(r"[一-鿿]{1,15}", s) for s in (sky, evening)):
        return None
    condition = sky if sky == evening else f"白天{sky}，夜间{evening}"
    temperatures = f"{low:g}到{high:g}度".replace("-", "零下")
    return f"本地{day}{condition}，气温{temperatures}。"
