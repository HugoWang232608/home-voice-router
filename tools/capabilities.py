"""按实际可见实体总结可查询内容。"""
import re
from policy.validator import operations


def describe_device(parent, kind, cat):
    rows = [e for e in cat.values() if e.parent == parent]
    if not rows:
        return "当前家里清单里没有匹配的设备。"
    if len({e.owner for e in rows}) != 1:
        return "有多台同名设备，请先给它们设置不同的名称。"
    print("ROOM_CAPABILITIES", parent, kind, flush=True)
    if kind == "control" and not any(operations(e) for e in rows):
        return parent + "目前只提供查询，没有开放控制操作。"
    fields = []

    def priority(e):
        if e.domain in ("media_player", "light", "fan", "climate"):
            return 0
        if re.search(r"环境参数|室内湿度推算值|室外环境温度|滤芯剩余|功耗参数|路由器|开关 开关|空气净化器 开关", e.name):
            return 1
        return {"sensor": 2, "select": 3, "switch": 4, "binary_sensor": 5, "number": 6}.get(e.domain, 7)
    for e in sorted(rows, key=priority):
        if re.search("调试|自定义服务 直流|开发者模式|增强 计算|不使用|同步时间|设置参数|参数合并|时间戳|日志类型|SN信息|经纬度|板卡SN|自定义喜好存储|参数下发|位置id|功能参数|参数$|设备参数|自定义服务 循环|节律灯节点|情景模式参数|绑定状态", e.name):
            continue
        ops = operations(e)
        if kind == "control" and not ops:
            continue
        if e.domain in ("event", "notify", "text", "button") and kind == "read":
            continue
        label = e.name.removeprefix(parent).strip()
        if e.domain in ("sensor", "binary_sensor", "select", "switch", "number"):
            label = label.split(" ")[-1].split("单位")[0]
        if e.domain == "climate":
            extras = ["工作模式", "目标温度", "室温"] if kind == "read" else ["工作模式", "目标温度"]
            if e.caps.get("fan_modes"):
                extras.append("风速")
            if e.caps.get("swing_modes"):
                extras.append("扫风")
            fields.extend(extras)
            continue
        if e.domain in ("fan", "light", "media_player"):
            if kind == "read":
                fields.append("播放状态" if e.domain == "media_player" else "开关")
            fields.extend({"speed": "风速", "oscillate": "摇头", "preset_mode": "预设模式", "brightness": "亮度", "kelvin": "色温", "effect": "灯光效果", "volume": "音量", "mute": "静音", "on": "开关", "play": "播放", "pause": "暂停", "next": "下一首", "prev": "上一首"}[op]
                          for op in ops if (kind == "control" or op not in ("play", "pause", "prev", "next")) and op in ("speed", "oscillate", "preset_mode", "brightness", "kelvin", "effect", "volume", "mute", "on", "play", "pause", "next", "prev"))
            continue
        if label and len(label) <= 18:
            fields.append(label)
    fields = list(dict.fromkeys(fields))
    if not fields:
        return parent + "暂无可列出的常用项目。"
    action = "可以控制" if kind == "control" else "可以查询"
    return parent + action + "、".join(fields[:8]) + ("等。" if len(fields) > 8 else "。")
