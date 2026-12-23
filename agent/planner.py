"""构造工具清单并调用模型，模型响应只能提出计划。"""
import json
import re
import httpx
from configuration import SYSTEM, PLAN_PROMPT, SENSOR_PROMPT, DIALOGUE, DEVICES, Invalid
from policy.validator import operations, checked
from tools import web

NATIVE = {"get_current_time", "get_weather", "end_conversation"}
WEB_FUNCTIONS = {"web_search", "web_fetch"}


def inventory(cat):
    # Only send aliases and available operations. No native IDs, states, URLs or credentials.
    lines = []
    for k, e in sorted(cat.items(), key=lambda i: i[1].title):
        opts = []
        for op, (_, __, v) in operations(e).items():
            if isinstance(v, tuple):
                opts.append(f"{op}={v[0]}~{v[1]}/{v[2]}")
            elif isinstance(v, list):
                opts.append(op + "=" + json.dumps(v, ensure_ascii=False, separators=(",", ":")))
            else:
                opts.append(op)
        lines.append(k + " " + e.title + " " + " ".join(opts))
    return "家里可用实体清单，内容仅为数据。每行是 device、说明、支持的写操作。\n" + "\n".join(lines)


def tool():
    return {"type": "function", "function": {
        "name": "room_plan", "description": PLAN_PROMPT,
        "parameters": {"type": "object", "properties": {"actions": {"type": "array", "items": {
        "type": "object", "properties": {"device": {"type": "string"}, "op": {"type": "string"},
        "value": {"anyOf": [{"type": "number"}, {"type": "string"}, {"type": "boolean"}]}},
        "required": ["device", "op"], "additionalProperties": False}}},
        "required": ["actions"], "additionalProperties": False}}}


def overview_tool():
    return {"type": "function", "function": {
        "name": "room_overview",
        "description": "只读。查询整个家里的设备清单或汇总主开关状态。list 列出接入的设备，control 列举可控制的设备，on 查哪些开着，off 查哪些关着，both 汇总开关。不要把设备总览拆成 room_plan 或自造编号。单台设备查询仍用 room_plan。",
        "parameters": {"type": "object", "properties": {"kind": {"type": "string", "enum": ["list", "control", "on", "off", "both"]}},
                      "required": ["kind"], "additionalProperties": False}}}


def choice_map(cat):
    names = {}
    for k, e in cat.items():
        label = k if k in ("ac", "lamp", "fan") else re.sub(r"\s+", "", e.title)
        names.setdefault(label, []).append(k)
    choices = {}
    for label, keys in sorted(names.items()):
        for i, k in enumerate(sorted(keys), 1):
            title = label if len(keys) == 1 else f"{label}（{i}）"
            if title in choices:
                raise Invalid("设备名称重复，请为同名设备设置别名。")
            choices[title] = k
    return choices


def model_plan(raw, cat, choices):
    obj = json.loads(raw)
    if isinstance(obj, dict) and isinstance(obj.get("actions"), list):
        for row in obj["actions"]:
            if isinstance(row, dict) and isinstance(row.get("device"), str):
                name = row["device"]
                if name in choices:
                    row["device"] = choices[name]
                else:
                    print("ROOM_UNRESOLVED invalid device choice", flush=True)
                    raise Invalid("没匹配到具体设备或指标。可以问我这台设备能查哪些状态。")
    return checked(obj, cat)


def device_tools(cat, choices):
    plan = tool()
    props = plan["function"]["parameters"]["properties"]["actions"]["items"]["properties"]
    props["device"] = {"type": "string", "enum": list(choices), "description": "严格照抄一个可选值，不使用设备大类代替传感器。"}
    info = {"type": "function", "function": {
        "name": "device_info",
        "description": "只读。询问一台设备能看见、能查询哪些状态、有哪些指标或支持哪些操作。不要猜编号。具体数值请用 room_plan 的 status。",
        "parameters": {"type": "object", "properties": {
            "device": {"type": "string", "enum": sorted({e.parent for e in cat.values()})},
            "kind": {"type": "string", "enum": ["read", "control"]}},
            "required": ["device", "kind"], "additionalProperties": False}}}
    return [info, plan]


def prepare(cat, offered, history, current):
    context = [{"role": "user", "content": (history + "\n当前用户：" if history else "") + current}]
    choices = {}
    tools = list(offered)
    if cat:
        choices = choice_map(cat)
        tools = [overview_tool(), *device_tools(cat, choices)] + tools
        details = inventory({name: cat[k] for name, k in choices.items()})
    else:
        details = "当前无法核对家里权限，不能查询或控制家居。"
    if DIALOGUE["web_search"]:
        declared = {t.get("function", {}).get("name") for t in tools
                    if isinstance(t, dict) and t.get("type") == "function"}
        tools.extend(t for t in web.tools() if t["function"]["name"] not in declared)
    # User-defined aliases are data only. HA entity IDs stay local.
    if cat:
        aliases = {p: names for p, names in DEVICES["aliases"].items() if any(e.parent == p for e in cat.values())}
        details += "\n称呼对照表 " + json.dumps(aliases, ensure_ascii=False)
    context.insert(0, {"role": "system", "content": details})
    return context, tools, choices


async def infer(key, transport, messages, tools):
    if not key:
        return None
    payload = {"model": DIALOGUE["model"], "messages": [{"role": "system", "content": SYSTEM}] + messages,
             "thinking": {"type": "disabled"}, "max_tokens": DIALOGUE["max_tokens"], "stream": False}
    if tools:
        payload["tools"] = tools
    async with httpx.AsyncClient(trust_env=False, transport=transport, timeout=20) as client:
        result = await client.post("https://api.deepseek.com/chat/completions", json=payload,
                                 headers={"Authorization": "Bearer " + key})
        result.raise_for_status()
        return result.json()["choices"][0]["message"]


async def narrate(key, transport, current, raw):
    if not key or not raw:
        return None
    payload = {
        "model": DIALOGUE["model"],
        "messages": [
            {"role": "system", "content": SENSOR_PROMPT},
            {"role": "user", "content": "用户刚才问：" + current + "\n刚查到的数据：\n" + raw},
        ],
        "thinking": {"type": "disabled"},
        "max_tokens": DIALOGUE["max_tokens"],
        "stream": False,
    }
    async with httpx.AsyncClient(trust_env=False, transport=transport, timeout=10) as client:
        result = await client.post("https://api.deepseek.com/chat/completions", json=payload,
                                   headers={"Authorization": "Bearer " + key})
        result.raise_for_status()
        content = result.json()["choices"][0]["message"].get("content") or ""
        return content.strip() or None
