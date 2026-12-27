"""把定时口令的动作部分编译为经过权限校验的计划，不下发设备指令。"""
import re
import unicodedata

from agent import intents, planner
from configuration import DEVICES, INTENTS, PERMISSIONS, Invalid, words
from policy.validator import Request, checked, operations


UNCLEAR = "请一次说清一台设备和要做的操作，例如打开空调。"
UNSAFE = re.compile(
    words(INTENTS["negative"] + INTENTS["query_prefixes"] + PERMISSIONS["outside_words"])
    + r"""|[?？“”「」"'‘’]|吗|是不是|是否|没有|现在|马上|立刻|立即|然后|同时|取消|删除"""
)
POWER_ON = words(INTENTS["power_on"] + ["启动", "开机", "打开来", "开起来"])
POWER_OFF = words(INTENTS["power_off"] + ["关机", "关上", "关起来"])
SETTING = r"(?:调到|调成|设置为|设为|切换到|换成|切到|改成|调至|开到)"
MODE_OPS = {
    "风扇": ("fan", "preset_mode"),
    "空调": ("climate", "fan_mode"),
    "空气净化器": ("select", "select"),
}


def _power(text, parent, cat):
    device = re.escape(parent)
    for op, verb in (("on", POWER_ON), ("off", POWER_OFF)):
        if not re.fullmatch(rf"(?:{verb}(?:一下)?{device}|(?:让)?{device}(?:给我)?{verb})", text):
            continue
        if parent in DEVICES["switches"]:
            key = intents.lookup(cat, parent, DEVICES["switches"][parent], "switch")
        else:
            key = next((key for key, name in DEVICES["roles"].items() if name == parent), None)
        if key:
            return checked({"actions": [{"device": key, "op": op}]}, cat)
    return []


def _setting(text, parent, cat):
    """按明确的档位或百分比约束模型，不允许推断相对值和附加操作。"""
    device = re.escape(parent)
    for name, metric, domain, op in (("风扇", "风速", "fan", "speed"), ("智能音箱", "音量", "media_player", "volume")):
        if parent != name:
            continue
        number = r"[0-9零一二两三四五六七八九十百]+"
        match = re.fullmatch(rf"(?:让)?{device}的?{metric}{SETTING}(?:百分之({number})|({number})%)", text)
        if match:
            value = intents.number(match[1] or match[2])
            return [(key, op, value) for key, entry in cat.items()
                    if entry.parent == parent and entry.domain == domain and op in operations(entry)]
    if parent not in MODE_OPS:
        return []
    domain, op = MODE_OPS[parent]
    options = []
    for key, entry in cat.items():
        if entry.parent != parent or entry.domain != domain:
            continue
        if domain == "select" and not entry.name.endswith("模式"):
            continue
        rule = operations(entry).get(op)
        for option in rule[2] if rule else ():
            if not isinstance(option, str) or not option:
                continue
            metric = "风速" if parent == "空调" else "模式"
            if re.fullmatch(rf"(?:让)?{device}(?:的?{metric})?(?:{SETTING}|吹){re.escape(option)}(?:模式)?", text):
                options.append((key, op, option))
    return options


async def _resolve_setting(text, parent, cat, llm):
    candidates = _setting(text, parent, cat)
    if len(candidates) != 1:
        raise Invalid(UNCLEAR)
    key, op, value = candidates[0]
    scoped = {key: cat[key]}
    expected = checked({"actions": [{"device": key, "op": op, "value": value}]}, scoped)
    if llm is None:
        return expected
    choices = planner.choice_map(scoped)
    tool = planner.device_tools(scoped, choices)[1]
    props = tool["function"]["parameters"]["properties"]["actions"]["items"]["properties"]
    props["op"]["enum"] = [op]
    messages = [
        {"role": "system", "content": planner.inventory({name: scoped[item] for name, item in choices.items()})},
        {"role": "user", "content": text},
    ]
    reply = await llm(messages, [tool])
    try:
        calls = reply["tool_calls"]
        if len(calls) != 1 or calls[0]["function"]["name"] != "room_plan":
            raise Invalid(UNCLEAR)
        plan = planner.model_plan(calls[0]["function"]["arguments"], scoped, choices)
    except (TypeError, ValueError, IndexError, KeyError):
        raise Invalid(UNCLEAR) from None
    if plan != expected:
        raise Invalid("定时动作和原话不一致，未创建任务。")
    return plan


async def resolve(text: str, cat, llm=None) -> list[Request]:
    if not isinstance(text, str) or not text.strip() or len(text) > 128:
        raise Invalid(UNCLEAR)
    raw = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    normalized = intents.normalize(raw)
    if any(UNSAFE.search(line) or intents.has_schedule(line.replace("百分之", "%")) for line in (raw, normalized)):
        raise Invalid("请把定时控制和其他请求分开说，未创建任务。")
    parent = intents.device_in(normalized, cat)
    if not parent:
        raise Invalid(UNCLEAR)
    canonical = intents.canonical(normalized)
    command = re.sub(r"(制冷|制热)(?:模式)?(?:调到|调至|设为|到)", r"\1", normalized)
    command = command.replace("亮度调至", "亮度调到")
    if parent == "空调":
        command = re.sub(r"^((?:打开|开启|开)空调)[,，]?(?:并且?|再)?(?:把)?(?:温度)?(?:设置为|设定为|设为|调到|调至|调成)", r"\1", command)
    if "把" in raw or "将" in raw:
        command = re.sub(r"关了$", "关闭", command)
        canonical = re.sub(r"关了$", "关闭", canonical)
    plan = intents.direct(command, cat) or _power(canonical, parent, cat)
    if not plan:
        plan = await _resolve_setting(canonical, parent, cat, llm)
    if any(step.op == "status" or step.entry.parent != parent for step in plan):
        raise Invalid(UNCLEAR)
    return plan
