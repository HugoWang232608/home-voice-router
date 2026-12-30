"""逐项复核实体，写入只发一次，状态回读有界重试。"""
import asyncio
from dataclasses import dataclass
import httpx
from agent import timing
from configuration import Invalid, MODES
from tools import discovery as area
from tools.mcp import Failure
from tools.query import batch, report, state, weather

STATE_RESULTS = {
    "off": ("off", "已关闭"), "play": ("playing", "正在播放"),
    "pause": ("paused", "已暂停"), "stop": ("idle", "已停止播放"),
}
ATTRIBUTES = {
    "temperature": ("temperature", "目标温度", "度"),
    "kelvin": ("color_temp_kelvin", "色温", "开尔文"),
    "speed": ("percentage", "风速", "%"),
    "effect": ("effect", "效果", ""),
    "fan_mode": ("fan_mode", "风速", ""),
    "swing_mode": ("swing_mode", "扫风模式", ""),
    "preset_mode": ("preset_mode", "预设模式", ""),
}


def resolve(action):
    fresh = area.catalog().get(action.device)
    if fresh != action.entry:
        raise Invalid("实体归属或权限已变化，已停止。")
    return fresh


def verified_result(action, row):
    op, target = action.op, action.value
    current = row["state"]
    attrs = row.get("attributes") or {}
    title = action.entry.title
    if op == "on":
        active = {"on"}
        if action.entry.domain == "climate":
            active.update(MODES, ("auto", "heat_cool"))
        if action.entry.domain == "media_player":
            active.update(("idle", "playing", "paused", "buffering"))
        return title + "已打开" if current in active else None
    if op in STATE_RESULTS:
        expected, message = STATE_RESULTS[op]
        return title + message if current == expected else None
    if op in MODES:
        return title + "已开启" + MODES[op] if current == op else None
    if op == "select":
        return f"{title}已设为{target}" if current == target else None
    if op == "set":
        return f"{title}已设为{target:g}{action.entry.unit}" if float(current) == target else None
    if op in ("mute", "oscillate"):
        field, name = ("is_volume_muted", "静音") if op == "mute" else ("oscillating", "摇头")
        return title + ("已开启" if target else "已关闭") + name if attrs.get(field) is target else None
    if action.entry.domain in ("light", "fan") and current != "on":
        return None
    if op in ("brightness", "volume"):
        field, scale, name = ("brightness", 255, "亮度") if op == "brightness" else ("volume_level", 1, "音量")
        value = attrs.get(field)
        if type(value) in (float, int) and 0 <= value <= scale and round(value * 100 / scale) == target:
            return f"{title}{name}已调至{target:g}%"
        return None
    if op in ATTRIBUTES:
        field, name, unit = ATTRIBUTES[op]
        value = attrs.get(field)
        if type(value) is not bool and value == target:
            spoken = f"{target:g}" if type(target) in (int, float) else target
            return f"{title}{name}已设为{spoken}{unit}"
    return None


async def readback(mcp, action):
    async with asyncio.timeout(1.5):
        for delay in (0, 0.15, 0.35):
            if delay:
                await asyncio.sleep(delay)
            fresh = resolve(action)
            try:
                row = await state(mcp, fresh)
            except Failure:
                continue
            result = verified_result(action, row)
            if result:
                return result
    raise Failure


@dataclass(frozen=True)
class PlanResult:
    text: str
    outcome: str = "ok"
    stage: str = ""
    spoken: str | None = None


async def execute(mcp, plan, *, strict=False):
    rows = None
    if not strict and len(plan) >= 3 and all(q.op == "status" for q in plan):
        try:
            rows = await batch(mcp, [(q.device, q.entry) for q in plan])
        except Invalid as exc:
            timing.mark("blocked", "scope")
            return PlanResult(str(exc), "blocked", "scope")
    results = []
    reads_failed = 0
    sent_only = False
    outcome, problem = "ok", ""
    for action in plan:
        stage = "scope"
        try:
            if action.op == "status":
                stage = "read"
                row = rows[action.device] if rows is not None else await state(mcp, resolve(action))
                results.append(report(action, row))
                continue
            resolve(action)
            stage = "write"
            with timing.device_step("write"):
                await mcp.write(action)
            if action.op in ("press", "prev", "next"):
                sent_only = True
                results.append("已发送指令，" + action.label())
            else:
                stage = "readback"
                with timing.device_step("verify"):
                    results.append(await readback(mcp, action))
        except asyncio.CancelledError:
            # 外层超时或客户端中止时，写命令可能已到达 HA。不得自动重发。
            if stage in ("write", "readback"):
                timing.mark("unconfirmed", stage)
            raise
        except Invalid as exc:
            if strict:
                raise
            if stage == "readback":
                outcome, problem = "unconfirmed", "readback"
            else:
                outcome, problem = ("partial" if len(results) > reads_failed else "blocked"), "scope"
            results.append(str(exc).rstrip("。"))
            break
        except (Failure, httpx.HTTPError, ValueError, KeyError, AttributeError, IndexError, TypeError,
                TimeoutError, StopAsyncIteration):
            if strict:
                raise
            if action.op == "status":
                reads_failed += 1
                results.append(action.entry.title + "暂时查不到")
            else:
                outcome, problem = "unconfirmed", stage
                results.append(action.entry.title + "的结果未确认，已停止后续操作")
                break
    else:
        if reads_failed:
            outcome, problem = ("partial" if reads_failed < len(results) else "unavailable"), "read"
        elif sent_only:
            outcome = "sent"
        elif any(action.op != "status" for action in plan):
            outcome = "verified"
    timing.mark(outcome, problem)
    spoken = weather(plan, rows) if rows and outcome == "ok" else None
    return PlanResult("。".join(results) + "。", outcome, problem, spoken)


async def run(mcp, plan, *, strict=False):
    return (await execute(mcp, plan, strict=strict)).text
