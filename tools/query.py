"""只读状态和语音播报。"""
from configuration import IDS, MODES, DEVICES
from tools.mcp import Failure
NAMES=DEVICES["roles"]

async def state(mcp, entry):
    result = await mcp.call("ha_get_state", {"entity_id": entry.eid})
    row = result.get("data", result)
    if row.get("entity_id") != entry.eid or row.get("state") in ("unavailable","unknown","",None):
        raise Failure
    return row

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
