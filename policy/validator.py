"""模型与本地规则共用的计划校验和 HA 服务参数映射。"""
from dataclasses import dataclass
import math
from configuration import Invalid, PERMISSIONS, MODES
from tools.discovery import Entry, UNAVAILABLE


def operations(e):
    # op -> fixed HA service, fixed data field, allowed value set/range
    if e.parent in PERMISSIONS['read_only_devices']:
        return {}
    d, c = e.domain, e.caps
    ops = {}

    def add(name, svc, field=None, values=None):
        ops[name] = (svc, field, values)
    if d in {"light", "switch", "fan", "climate"}:
        add("on", "turn_on")
        add("off", "turn_off")
    if d == "light":
        if set(c.get("supported_color_modes") or [])-{"onoff", "unknown"}:
            add("brightness", "turn_on", "brightness_pct", (1, 100, 1))
        if "min_color_temp_kelvin" in c and "max_color_temp_kelvin" in c:
            add("kelvin", "turn_on", "color_temp_kelvin", (c["min_color_temp_kelvin"], c["max_color_temp_kelvin"], 1))
        if c.get("effect_list"):
            add("effect", "turn_on", "effect", c["effect_list"])
    if d == "climate":
        for mode in MODES:
            if mode in c.get("hvac_modes", []):
                add(mode, "set_hvac_mode", "hvac_mode", mode)
        if "min_temp" in c and "max_temp" in c:
            add("temperature", "set_temperature", "temperature", (c["min_temp"], c["max_temp"], c.get("target_temp_step") or 0.5))
        for key in ("fan_mode", "swing_mode", "preset_mode"):
            if c.get(key + "s"):
                add(key, "set_" + key, key, c[key + "s"])
    if d == "fan":
        if e.features & 1:
            add("speed", "set_percentage", "percentage", (1, 100, 1))
        if e.features & 2:
            add("oscillate", "oscillate", "oscillating", [True, False])
        if c.get("preset_modes"):
            add("preset_mode", "set_preset_mode", "preset_mode", c["preset_modes"])
    if d == "select" and c.get("options"):
        add("select", "select_option", "option", c["options"])
    if d == "number" and "min" in c and "max" in c:
        add("set", "set_value", "value", (c["min"], c["max"], c.get("step") or 0))
    if d == "button":
        add("press", "press")
    if d == "media_player":
        for bit, op, svc in [(1, "pause", "media_pause"), (16384, "play", "media_play"), (4096, "stop", "media_stop"),
                           (16, "prev", "media_previous_track"), (32, "next", "media_next_track"),
                           (128, "on", "turn_on"), (256, "off", "turn_off")]:
            if e.features & bit:
                add(op, svc)
        if e.features & 4:
            add("volume", "volume_set", "volume_level", (0, 100, 1))
        if e.features & 8:
            add("mute", "volume_mute", "is_volume_muted", [True, False])
    # Never relay raw text instructions, service names, scripts, target sets or admin switches.
    return ops

LABELS = {"on": "打开", "off": "关闭", "press": "按下", "pause": "暂停", "play": "播放", "stop": "停止播放", "prev": "上一首", "next": "下一首",
        "brightness": "设置亮度", "speed": "设置风速", "volume": "设置音量", "temperature": "调温", "kelvin": "设置色温", "set": "设置",
        "effect": "设置效果", "select": "选择", "oscillate": "设置摇头", "preset_mode": "设置预设", "swing_mode": "设置扫风",
        "fan_mode": "设置风速模式", "mute": "设置静音", **{k: "开启" + v for k, v in MODES.items()}}


@dataclass(frozen=True)
class Request:
    device: str
    entry: Entry
    op: str
    value: object = None

    def label(self):
        extra = "" if self.value is None else "为" + ("开启" if self.value is True else "关闭" if self.value is False else str(self.value))
        if self.op in ("brightness", "volume", "speed"):
            extra += "%"
        if self.op == "temperature":
            extra += "度"
        return LABELS[self.op] + self.entry.title + extra

    def service(self):
        rule = operations(self.entry).get(self.op)
        if not rule:
            raise Invalid("该实体不支持此操作。")
        svc, key, allowed = rule
        v = self.value
        bad = Invalid("参数超出这个设备允许的范围。")
        if allowed is None or isinstance(allowed, str):
            if v is not None:
                raise bad
            v = allowed
        elif isinstance(allowed, list):
            if not any(type(v) is type(z) and v == z for z in allowed):
                raise bad
        elif isinstance(allowed, tuple):
            lo, hi, step = allowed
            if type(v) not in (int, float) or not lo <= v <= hi or not math.isfinite(v):
                raise bad
            if step and abs((v-lo) / step-round((v-lo) / step)) > 1e-6:
                raise bad
            if self.op == "volume":
                v = v / 100
        else:
            raise bad
        return dict(domain=self.entry.domain, service=svc, entity_id=self.entry.eid, data={key: v} if key else {}, wait=False)


def checked(obj, cat):
    if type(obj) != dict or set(obj) != {"actions"} or type(obj["actions"]) != list or not 1 <= len(obj["actions"]) <= max(PERMISSIONS["max_reads"], PERMISSIONS["max_writes"]):
        raise Invalid("计划为空或超出单次查询数量限制。")
    plan = []
    for row in obj["actions"]:
        if type(row) != dict or not {"device", "op"} <= row.keys() <= {"device", "op", "value"} or not isinstance(row["device"], str) or not isinstance(row["op"], str):
            raise Invalid("无效设备参数。")
        key = row["device"]
        if key not in cat:
            raise Invalid(UNAVAILABLE)
        q = Request(key, cat[key], row["op"], row.get("value"))
        if q.op == "status":
            if q.value is not None:
                raise Invalid("查询不需要参数。")
        else:
            q.service()
        if any(t.device == key and not (q.entry.domain == "climate" and t.op in ("on", "heat", "cool") and q.op == "temperature") for t in plan):
            raise Invalid("同一实体存在冲突，请分开说。")
        plan.append(q)
    if all(t.op == "status" for t in plan) and len(plan) > PERMISSIONS["max_reads"]:
        raise Invalid("请求的查询数量超出上限。")
    if any(t.op != "status" for t in plan) and (len(plan) > PERMISSIONS["max_writes"] or any(t.op == "status" for t in plan)):
        raise Invalid("请将查询和控制分开，并检查单次操作数量。")
    return plan
