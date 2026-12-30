"""按实体所属设备去重，区分主开关、充电端口及附加功能。"""
import asyncio
import httpx
from agent import timing
import re
from configuration import DEVICES, Invalid
from policy.validator import operations
from tools import discovery as area
from tools.mcp import Failure, MCP
from tools.query import batch, state as read_state


def room_targets(cat):
    groups = {}
    for k, e in cat.items():
        groups.setdefault(e.owner, []).append((k, e))
    targets = []
    no_power = []
    for entries in groups.values():
        parent = entries[0][1].parent
        if parent in DEVICES["ports"]:
            for port in DEVICES["ports"][parent]:
                picks = [(key, e) for key, e in entries if e.domain == "switch" and re.search(r"(?:^| )" + port + r"口?开关$", e.name)]
                targets.append(("port", port, picks[0] if len(picks) == 1 else None))
            continue
        if parent == "路由器":
            no_power.append(parent)
            continue
        if parent in DEVICES["switches"]:
            name = DEVICES["switches"][parent]
            picks = [(k, e) for k, e in entries if e.domain == "switch" and e.name == name]
        else:
            picks = [(k, e) for k, e in entries if e.domain in {"climate", "fan", "light", "media_player"}]
            if not picks:
                picks = [(k, e) for k, e in entries if e.domain == "switch" and e.name in ("开关", "开关 开关", parent + " 开关")]
        if not picks and not any(operations(e) for _, e in entries):
            no_power.append(parent)
        else:
            targets.append(("main", parent, picks[0] if len(picks) == 1 else None))
    return targets, no_power


def room_state(entry, state):
    if not isinstance(state, str):
        return "?"
    if state == "off":
        return "off"
    if state == "on":
        return "on"
    if entry.domain == "climate" and state in ("cool", "heat", "auto", "heat_cool", "dry", "fan_only"):
        return "on"
    if entry.domain == "media_player":
        return {"playing": "播放中", "paused": "已暂停", "idle": "空闲", "standby": "待机", "buffering": "缓冲中"}.get(state, "?")
    return "?"


async def room_overview(url, transport, kind, cat):
    if kind == "fragment":
        return "你是想问有哪些设备，还是哪些设备开着？"
    if not cat:
        timing.mark("unavailable", "scope")
        return "暂时无法核对家里设备权限，没能查询。"
    if kind in ("list", "control"):
        names = {}
        for e in cat.values():
            if kind == "list" or operations(e):
                names[e.owner] = e.parent
        print("ROOM_INVENTORY", kind, len(names), flush=True)
        return ("家里已接入" if kind == "list" else "可以控制") + str(len(names)) + "台设备，分别是" + "、".join(sorted(names.values())) + "。"
    targets, no_power = room_targets(cat)
    results = {}

    async def read():
        async with httpx.AsyncClient(trust_env=False, transport=transport) as client:
            mcp = MCP(url, client)
            pairs = [pair for _, _, pair in targets if pair]
            if len(pairs) >= 3:
                rows = await batch(mcp, pairs)
                if rows is not None:
                    for k, e in pairs:
                        if k in rows:
                            results[k] = room_state(e, rows[k]["state"])
                    return
            for group, name, pair in targets:
                if pair is None:
                    continue
                k, e = pair
                if area.catalog().get(k) != e:
                    raise Invalid("家里设备权限发生变化，请重新查询。")
                try:
                    row = await read_state(mcp, e)
                    results[k] = room_state(e, row["state"])
                except (Failure, httpx.HTTPError, ValueError, TypeError, KeyError, IndexError, AttributeError, TimeoutError, StopAsyncIteration):
                    continue
    try:
        await asyncio.wait_for(read(), timeout=7)
    except TimeoutError:
        pass
    if area.catalog() != cat:
        timing.mark("blocked", "scope")
        return "家里设备清单发生变化，请重新查询。"
    print("ROOM_POWER", kind, "read", len(results), "of", len(targets), flush=True)
    enabled, disabled, ports, closed, other, unknown = [], [], [], [], [], []
    for group, name, pair in targets:
        state = results.get(pair[0], "?") if pair else "?"
        if state == "?":
            unknown.append(("充电站" if group == "port" else "") + name)
        elif group == "port":
            (ports if state == "on" else closed).append(name)
        elif state in ("on", "off"):
            (enabled if state == "on" else disabled).append(name)
        else:
            other.append(name + state)
    lines = []
    if kind != "off":
        if enabled:
            lines.append("开着的有" + "、".join(enabled))
        if ports:
            lines.append("充电站" + "、".join(ports) + "口已开启")
    if kind != "on":
        if disabled:
            lines.append("关着的有" + "、".join(disabled))
        if closed:
            lines.append("充电站" + "、".join(closed) + "口已关闭")
    if not lines:
        if not (enabled or disabled or ports or closed):
            lines.append("没有查到明确的开关状态")
        else:
            lines.append("已查明的主开关和端口中，没有" + ("关闭" if kind == "off" else "开启") + "的")
    if other:
        lines.append("、".join(other))
    if unknown:
        timing.mark("partial" if len(unknown) < len(targets) else "unavailable", "read")
        lines.append("、".join(unknown) + "状态未知")
    if no_power:
        lines.append("、".join(no_power) + "没有电源状态")
    return "。".join(lines) + "。"
