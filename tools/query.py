"""只读状态和语音播报。"""
import re
import httpx
from configuration import INTENTS, IDS, MODES, DEVICES, Invalid
from tools import discovery
from tools.mcp import Failure
NAMES=DEVICES["roles"]

async def state(mcp, entry):
    result = await mcp.call("ha_get_state", {"entity_id": entry.eid})
    row = result.get("data", result)
    if not valid(row, entry):
        raise Failure
    return row


def valid(row, entry):
    return (isinstance(row, dict) and row.get("entity_id") == entry.eid
            and row.get("state") not in ("unavailable", "unknown", "", None))


async def batch(mcp, pairs):
    """一次请求一份新权限快照。None 表示旧版协议，空字典表示没有可用结果。"""
    current = discovery.catalog()
    if any(current.get(k) != e for k, e in pairs):
        raise Invalid("实体归属或权限已变化，已停止。")
    try:
        result = await mcp.call("ha_get_state", {"entity_id": [e.eid for _, e in pairs],
                                "fields": ["entity_id", "state", "attributes"]})
    except Failure:
        return None
    except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        return {}
    data = result.get("data", result) if isinstance(result, dict) else None
    rows = data.get("states") if isinstance(data, dict) else None
    if not isinstance(rows, dict):
        return None
    return {k: rows[e.eid] for k, e in pairs if valid(rows.get(e.eid), e)}


def weather(plan, rows):
    """只处理本机七项实时天气。预警原样保留，字段不匹配时走通用播报。"""
    fields = ("室外温度", "室外湿度", "实时天气", "实时风速", "气象预警", "生活指数", "空气质量")
    device = INTENTS["sensor_queries"].get("天气预报", {}).get("device")
    if len(plan) != len(fields) or any(q.entry.parent != device or q.entry.name != field
                                      for q, field in zip(plan, fields)):
        return None
    values = []
    for q, expected in zip(plan, ("度", "%", "", "km/h", "", "", "")):
        row = rows.get(q.device)
        if not row:
            return None
        value = str(row["state"]).strip()
        unit = (row.get("attributes") or {}).get("unit_of_measurement") or q.entry.unit
        if not value or len(value) > 255 or {"°C":"度", "℃":"度"}.get(unit, unit) != expected:
            return None
        if expected:
            if not re.fullmatch(r"-?\d{1,3}(?:\.\d+)?", value):
                return None
            value = value.removesuffix(".0")
        values.append(value)
    temp, humidity, sky, wind, alert, index, air = values
    if re.search("[a-zA-Z]", sky + index + air + alert):
        return None
    # “室外”只修饰温度，避免它和以“阴”开头的天气连读。
    condition = {"阴": "是阴天", "阴天": "是阴天", "晴": "是晴天", "晴天": "是晴天"}.get(sky, sky)
    temp = temp.replace("-", "零下")
    air = re.sub(r"\s*[（(](\d+)[）)]$", r"，指数\1", air)
    return (f"现在{condition}，室外温度{temp}度，湿度{humidity}%，风速每小时{wind}公里，{index}。"
            f"空气质量{air}。{alert.rstrip('。')}。")

def describe(dev, row):
    s = row["state"]
    attr = row.get("attributes") or {}
    text = NAMES[dev]+{"on":"已打开","off":"已关闭",**MODES}.get(s,"状态未知")
    if dev=="ac":
        for label,key in [("目标温度","temperature"),("当前室温","current_temperature")]:
            if type(attr.get(key)) in (int,float):
                text += f"，{label}{attr[key]:g}度"
    if dev=="lamp" and s=="on" and type(attr.get("brightness")) in (int,float):
        text += f"，亮度{round(attr['brightness']*100/255)}%"
    return text

def report(q,row):
    e=q.entry
    if q.device in IDS:
        return describe(q.device,row)
    attr=row.get("attributes") or {}
    state=str(row["state"])
    label=e.title.replace(" 环境参数 ","").replace(" 增强 室内湿度推算值","估算的室内湿度").replace(" 机器状态 室外环境温度","室外温度")
    unit=attr.get("unit_of_measurement") or e.unit
    spoken={"°C":"度","℃":"度","μg/m³":"微克每立方米","h":"小时","d":"天"}.get(unit,unit)
    if state in ("on","off"):
        return label+("已开启" if state=="on" else "已关闭")
    if e.domain=="media_player" and type(attr.get("volume_level")) in (int,float):
        return label+"音量"+str(round(attr["volume_level"]*100))+"%"
    return label+"是"+state[:90]+spoken
