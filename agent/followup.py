"""对话中的设备指代和相对数值。只接受完整短句，不复用历史操作或读数。"""
from dataclasses import dataclass
import re

from agent import intents, planner
from configuration import DEVICES, INTENTS, MODES, PERMISSIONS, Invalid, words
from policy.validator import checked, operations

UNCLEAR = "请说清楚要操作哪台设备。"
BAD_STATE = "没能确认设备当前设置，这次没有调节。"
UNSAFE = re.compile(words(PERMISSIONS["outside_words"] + INTENTS["unsupported_lights"]
                          + INTENTS["negative"]) + r"""|[“”「」"'‘’]|取消|拒绝""")
FAILED = re.compile(r"失败|未确认|未执行|没(?:有)?(?:能|执行|操作|调节|查到|待执行)|不能|不支持|不可用|"
                    r"暂时|没听|查不到|无法|未开放|请(?:再|说|指定)|权限|超出|定时|错误|越界")
METRICS = {"温度": "temperature", "亮度": "brightness", "风速": "speed", "音量": "volume"}
# 属性、相对步长、HA 读数的百分之百刻度（温度保留原单位）。
VALUES = {"climate": ("temperature", "temperature", 1, None),
          "light": ("brightness", "brightness", 10, 255),
          "fan": ("speed", "percentage", 10, 100),
          "media_player": ("volume", "volume_level", 5, 1)}
NUM = r"[0-9.点零一二两三四五六七八九十百]{1,8}"
METRIC = r"(温度|亮度|风速|音量)?"
RELATIVE = re.compile(METRIC + r"(?:再|继续)?(?:调|调得|调节)?"
                      r"(升高?|降低?|提[高升]|增加?|减少?|加|高|低|亮|暗|大|小|快|慢|强|弱)"
                      rf"(一点点?|点儿?|1点|一些|半度|{NUM}度|百分之{NUM}|{NUM}%|{NUM}个百分点)")
ABSOLUTE = re.compile(METRIC + rf"(?:再)?(?:调到|调成|调至|改成|设为|设到|设置为)({NUM}度半?|百分之{NUM}|{NUM}%)")
POWER = re.compile(r"(?:再)?(打开|开启|关掉|关闭|关|开)(?:一下)?(?:它|这个|那个)?|(?:再)?(关了|开了)")
STATUS = re.compile(r"(?:现在|目前)?(?:是)?(?:什么状态|状态|开着吗|关着吗|开了吗|关了吗|开没开|还开着吗|"
                    r"几度|多少度|(?:温度|亮度|风速|音量)(?:是)?多少度?)[呀啊呢]?")


def primary(parent, cat):
    for key, name in DEVICES["roles"].items():
        if name == parent and key in cat and cat[key].parent == parent:
            return key
    if parent in DEVICES["switches"]:
        return intents.lookup(cat, parent, DEVICES["switches"][parent], "switch")
    if parent == "智能音箱":
        keys = [k for k, e in cat.items() if e.parent == parent and e.domain == "media_player"]
        if len(keys) == 1:
            return keys[0]
    raise Invalid(UNCLEAR)


def plan(cat, key, op, value=None):
    return checked({"actions": [dict(device=key, op=op, value=value)]}, cat)


def parts(s, parent):
    text = re.sub(r"^(?:那么|那就|那)?[,]?(?:现在)?(?:再把|把)?", "", intents.canonical(s))
    if parent:
        if not text.startswith(parent):
            return ""
        text = text[len(parent):]
    else:
        text = re.sub(r"^(?:它|这个|那个)", "", text)
    return text.removeprefix("的")


def subject(history, cat):
    """历史助手回复只能阻断指代，不能指定设备。"""
    for line in reversed(history.splitlines()):
        if line.startswith("助手："):
            if intents.SCHEDULE_UNSUPPORTED in line:
                raise Invalid(intents.SCHEDULE_UNSUPPORTED)
            if FAILED.search(line):
                break
            continue
        if not line.startswith("用户："):
            break
        raw = line[3:]
        s = intents.normalize(raw)
        if intents.has_schedule(raw):
            raise Invalid(intents.SCHEDULE_UNSUPPORTED)
        if (UNSAFE.search(raw) or UNSAFE.search(s) or planner.WEB_REQUEST.search(s)
                or planner.WEATHER.search(s) or planner.CLOCK.search(s)):
            break
        parents = intents.devices_in(s, cat)
        if len(parents) > 1:
            break
        parent = next(iter(parents), None)
        tail = parts(s, parent)
        if parent:
            # 单独提到设备的说明、商品或新闻不能成为控制目标。
            if (s == parent or intents.local(intents.canonical(s)) or
                    any(pattern.fullmatch(tail) for pattern in (POWER, STATUS, ABSOLUTE, RELATIVE)) or
                    re.fullmatch(rf"(?:现在)?(?:{intents.ON}|{intents.OFF})(?:一下)?{re.escape(parent)}",
                                 intents.canonical(s))):
                return parent
            break
        if not any(pattern.fullmatch(tail) for pattern in (POWER, STATUS, ABSOLUTE, RELATIVE)):
            break
    raise Invalid(UNCLEAR)


def amount(token, percent):
    degrees = token.endswith(("度", "度半"))
    if degrees == percent:
        raise Invalid("单位与设备不匹配，这次没有调节。")
    if token == "半度":
        return 0.5
    return intents.number(token.removeprefix("百分之").removesuffix("个百分点").removesuffix("%").removesuffix("度"))


@dataclass(frozen=True)
class Relative:
    key: str
    op: str
    delta: float

    def resolve(self, cat, row):
        entry = cat[self.key]
        _, field, _, scale = VALUES[entry.domain]
        if entry.domain == "climate":
            active = {*MODES, "auto", "heat_cool", "on"}
        elif entry.domain == "media_player":
            active = {"on", "idle", "playing", "paused", "buffering"}
        else:
            active = {"on"}
        if row.get("state") not in active:
            raise Invalid("设备没有开启或状态不明确，这次没有调节。")
        attrs = row.get("attributes")
        value = attrs.get(field) if isinstance(attrs, dict) else None
        if type(value) not in (float, int):
            raise Invalid(BAD_STATE)
        if scale is not None:
            if not 0 <= value <= scale:
                raise Invalid(BAD_STATE)
            value = round(value * 100 / scale)
        # 当前值和新值都须符合该实体当前范围和步长。
        plan(cat, self.key, self.op, value)
        return plan(cat, self.key, self.op, value + self.delta)


def parse(s, history, cat):
    parent = intents.device_in(s, cat)
    tail = parts(s, parent)
    relative = RELATIVE.fullmatch(tail)
    absolute = ABSOLUTE.fullmatch(tail)
    power = POWER.fullmatch(tail) if not parent else None
    status = STATUS.fullmatch(tail) if not parent and re.search("它|这个|那个", s) else None
    if not (relative or absolute or power or status):
        # 模糊的多目标或不支持的相对调整不能退回模型猜数值。
        if (not planner.WEATHER.search(s) and not planner.CLOCK.search(s)
                and re.search(r"(?:调[亮暗高低大小]|升|降|加|减|再[亮暗高低大小快慢])(?:一点|1点|半度|[零一二两三四五六七八九十\d]+度)", s)
                and not re.search(r"不|别|吗|怎么|为什么|解释|如果", s)):
            raise Invalid("请说清一台设备和调节幅度。")
        return None
    if not parent and not history and tail in ("开", "关", "开了", "关了"):
        raise Invalid(UNCLEAR)
    key = primary(parent or subject(history, cat), cat)
    if status:
        return plan(cat, key, "status")
    if power:
        verb = power[1] or power[2]
        return plan(cat, key, "off" if "关" in verb else "on")
    entry = cat[key]
    if entry.domain not in VALUES:
        raise Invalid("该设备不支持这种调节。")
    op, _, step, scale = VALUES[entry.domain]
    metric = (relative or absolute)[1]
    if op not in operations(entry) or (metric and METRICS[metric] != op):
        raise Invalid("请说明这台设备要调节的项目。")
    if absolute:
        return plan(cat, key, op, amount(absolute[2], scale is not None))
    verb, token = relative[2], relative[3]
    if ((verb in ("亮", "暗") and op != "brightness")
            or (verb in ("快", "慢", "强", "弱") and op != "speed")
            or (verb in ("大", "小") and op == "temperature")):
        raise Invalid(UNCLEAR)
    delta = step if re.fullmatch(r"一点点?|点儿?|1点|一些", token) else amount(token, scale is not None)
    if not delta:
        raise Invalid("请说清楚要调节多少。")
    return Relative(key, op, -delta if verb[0] in "降减低暗小慢弱" else delta)
