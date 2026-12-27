"""只读地识别管理口令和筛选已登记的任务。"""
from datetime import datetime, timedelta
import re
import unicodedata

from agent import intents
from agent.schedule_time import CLOCK, DATE, day_options, integer, parse_time
from configuration import Invalid


TARGET = "请说清要取消的任务，例如取消一号定时任务。"
UNKNOWN = "没听清要查找的任务，请说任务编号、设备名或准确时刻。"
NOUN = r"(?:定时任务|预约任务|定时器|定时|预约|任务)"
REMOVE = r"(?:取消掉?|删除|删掉|移除|清空|撤销)了?"
QUERY = r"(?:还?有(?:哪些|什么|多少个?|几个|啥)|还?有没有|查一下|看看|查看|查询|列出|显示|查查|查下|列一下|告诉我|报一下|读一下)"
NUMBER = r"(?:\d{1,9}|[零〇一二两三四五六七八九十幺]{1,3})"
POSITION = re.compile(rf"第({NUMBER})(?:个|条)?")
IDENTIFIER = re.compile(rf"(?:编号为?|第(?={NUMBER}号))?({NUMBER})号?")
QUESTION = re.compile(r"""[?？“”「」"'‘’]|吗|么|能否|可以|是否|想知道|不要|不想|先别|不用|如果|假如|解释|没有""")


def classify(text: str) -> tuple[str, str] | None:
    """列表可省略筛选词。取消全部仅接受独立、明确的全量口令。"""
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).strip("。.!！,")
    text = re.sub(r"^(?:小爱同学,?)?(?:麻烦|请)?你?(?:帮我|替我|给我)?(?:把|将)?", "", text)
    text = re.sub(r"(?:一下|吧|谢谢)$", "", text)
    noun = re.search(NOUN, text)
    remove = re.search(REMOVE, text)
    if not noun and not (remove and (intents.has_schedule(text) or re.search(rf"{NUMBER}号$", text))):
        return None
    if remove:
        if QUESTION.search(text) or len(re.findall(REMOVE, text)) != 1:
            raise Invalid(TARGET)
        if remove.start() == 0:
            target = text[remove.end():].removeprefix("一下")
        elif remove.end() == len(text):
            target = text[:remove.start()]
        else:
            raise Invalid(TARGET)
        if re.fullmatch(rf"(?:我的)?(?:所有|全部)的?(?:我的)?{NOUN}都?|{NOUN}(?:全部|所有)", target):
            if "定时" not in target and "任务" not in target:
                raise Invalid(TARGET)
            return "cancel", "全部"
        kind = "cancel"
    else:
        target = text.rstrip("?？")
        if not re.search(QUERY, target) and not re.fullmatch(rf"(?:我的)?{NOUN}(?:列表|清单)?", target):
            return None
        target = re.sub(QUERY, "", target)
        target = re.sub(r"^(?:我(?:现在|目前)?|现在|目前)的?", "", target)
        target = re.sub(r"(?:列表|清单|吗|呢|呀|啊)$", "", target)
        kind = "list"
    target = target.removeprefix("我的")
    if kind == "list" and target.endswith("的"):
        target = target.removesuffix("的")
    target = re.sub(rf"的?{NOUN}$", "", target)
    target = re.sub(rf"^{NOUN}(?:编号为?)?", "", target)
    if kind == "cancel" and target in ("", "全部", "所有"):
        raise Invalid(TARGET)
    if kind == "list" and target in ("所有", "全部"):
        target = ""
    return kind, target


def _filter_time(selector, tasks, now):
    text = re.sub(r"([明今每])([早晚])", r"\1天\2", selector)
    masked = intents.MEASUREMENT.sub(lambda match: "_" * len(match[0]), text)
    match = CLOCK.search(masked)
    if match:
        when, _ = parse_time(match[0], now)
        tasks = [task for task in tasks if task.when.at.time() == when.at.time()]
        date = match["date"]
        if date and not when.weekdays:
            tasks = [task for task in tasks if not task.when.weekdays and task.when.at.date() == when.at.date()]
        elif when.weekdays:
            tasks = [task for task in tasks if task.when.weekdays == when.weekdays]
    else:
        match = re.search(DATE, text)
        if not match:
            return text, tasks
        weekdays, offsets = day_options(match[0], now)
        if weekdays:
            tasks = [task for task in tasks if task.when.weekdays == weekdays]
        else:
            day = (now + timedelta(days=offsets[0])).date()
            tasks = [task for task in tasks if not task.when.weekdays and task.when.at.date() == day]
    before = text[:match.start()].removesuffix("在").removesuffix("的")
    after = text[match.end():].removeprefix("的")
    return before + after, tasks


def select(selector: str, tasks: list, now: datetime, cat: dict) -> list:
    """编号在取消后仍稳定；只在明确使用序数词时按播报顺序选择。"""
    if selector in ("", "全部"):
        return list(tasks)
    position = POSITION.fullmatch(selector)
    if position:
        index = integer(position[1]) - 1
        return [tasks[index]] if 0 <= index < len(tasks) else []
    identifier = IDENTIFIER.fullmatch(selector)
    if identifier:
        task_id = int(identifier[1]) if identifier[1].isdecimal() else integer(identifier[1])
        return [task for task in tasks if task.id == task_id]
    remaining, tasks = _filter_time(selector, tasks, now)
    if not remaining:
        return tasks
    if intents.has_schedule(remaining.replace("百分之", "")) or "?" in remaining or "？" in remaining:
        raise Invalid(UNKNOWN)
    text = intents.canonical(remaining.removeprefix("把"))
    parent = intents.device_in(text, cat)
    if not parent:
        raise Invalid(UNKNOWN)
    tasks = [task for task in tasks if task.parent == parent]
    if text == parent:
        return tasks
    direct = intents.local(text)
    if direct and all(action.op != "status" for action in direct):
        expected = [(action.op, action.value) for action in direct]
    elif re.fullmatch(rf"{intents.ON}{re.escape(parent)}|{re.escape(parent)}{intents.ON}", text):
        expected = [("on", None)]
    elif re.fullmatch(rf"{intents.OFF}{re.escape(parent)}|{re.escape(parent)}{intents.OFF}", text):
        expected = [("off", None)]
    else:
        return [task for task in tasks if task.label == text]
    return [task for task in tasks if [(action["op"], action.get("value")) for action in task.actions] == expected]
