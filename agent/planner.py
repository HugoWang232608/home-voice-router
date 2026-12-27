"""构造工具清单并调用模型，模型响应只能提出计划。"""
import json
import re
import httpx
from agent import intents
from configuration import SYSTEM, PLAN_PROMPT, SENSOR_PROMPT, DIALOGUE, DEVICES, PERMISSIONS, Invalid
from policy.validator import operations, checked
from tools import web

NATIVE = {"get_current_time", "get_weather", "end_conversation"}
WEB_FUNCTIONS = {"web_search", "web_fetch"}
WEB_REQUEST = re.compile(r"https?://|联网(?!数|的?设备|的?终端)|上网查|搜一下|搜一搜|搜索|搜搜|网上查|查网页|新闻|资讯|汇率|股价|热搜|头条|"
                         r"价格|多少钱|售价|想买|选购|值得买|推荐一[款台个]|哪[款家]好|评测", re.I)
WEATHER = re.compile(r"天气|气温|下雨|下雪|降雨|降水|几级风|带伞|有雨|会晴|预报|气象|外面.*(?:冷|热|几度|多少度)|穿什么|穿衣")
CLOCK = re.compile(r"几点(?:钟|几分)?了?[吗呢呀啊]?$|现在.{0,3}时间|今天.{0,3}(?:几号|星期几|周几|日期)|报时")
HOME = re.compile(r"房间|屋里|家里|室内|全屋|设备|电器|传感器|室温|温湿度|空气质量|网速|音量|亮度|色温|制冷|制热|扫风|摇头|"
                  r"没关|开着|关着|开机|关机|调[高低大小亮暗]|[升降].{0,2}度|[冷热亮暗]一点|太[冷热亮暗]|睡觉|睡了|出门|回家|离家|起床|"
                  r"第[一二三四五六七八九十\d]+项|它能看")
CHAT = re.compile(r"(?:你好|您好|嗨|哈[喽啰]|在吗|谢谢你?|早安|早上好|晚上好|晚安|你是谁|你叫什么名字|你好吗|你会做什么|陪我聊聊)[呀啊嘛吗呢]?|"
                  r"(?:讲|说|来|编|写).{0,6}(?:故事|笑话|首诗|绕口令).*")
FOLLOWUP = re.compile(r"^(?:那|再|它|这个|那个|继续|还有|刚才|上面|刚刚|换一个|为什么$)|(?:呢|一点)$")
ADJUST = re.compile(r"它们?|^(?:那就|那|再|继续)?(?:调|设|升|降|加|减|开|关|亮|暗|大点|小点)|[零一二两三四五六七八九十\d]+(?:度|%)$")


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
        "description": "只读。查询整个区域的设备清单或汇总主开关状态。list 列出接入的设备，control 列举可控制的设备，on 查哪些开着，off 查哪些关着，both 汇总开关。不要把设备总览拆成 room_plan 或自造编号。单台设备查询仍用 room_plan。",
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


def route(cat, current, previous=()):
    text = intents.normalize(current)
    if WEB_REQUEST.search(text):
        return "web", set()
    greeting = re.sub(r"^小爱同学[,， ]*", "", current).strip(" \t\n。.!！,，?？")
    if CHAT.fullmatch(greeting) or CHAT.fullmatch(text):
        return "chat", set()
    named = intents.devices_in(text, cat)
    if not named - {"天气"}:
        if WEATHER.search(text):
            return "get_weather", set()
        if CLOCK.search(text):
            return "get_current_time", set()
    if not named and (FOLLOWUP.search(text) or ADJUST.search(text)):
        for line in reversed(previous):
            if any(word in line for word in PERMISSIONS["outside_words"]):
                break
            earlier = intents.normalize(line)
            if WEB_REQUEST.search(earlier) or CLOCK.search(earlier) or CHAT.fullmatch(line):
                break
            candidates = intents.devices_in(earlier, cat)
            if WEATHER.search(earlier) and not candidates - {"天气"}:
                if re.search(r"今天|明天|后天|周[一二三四五六日天]|晚上|下午|早上", text):
                    return "get_weather", set()
                break
            if (candidates or ADJUST.search(earlier)) and intents.has_schedule(line):
                if not re.search(r"现在|马上|立刻|立即", text):
                    raise Invalid(intents.SCHEDULE_UNSUPPORTED)
            if candidates:
                if len(candidates) > 1 and "它们" not in text:
                    raise Invalid("请说清楚要操作哪台设备。")
                named = candidates
                break
            if not ADJUST.search(earlier):
                break
        if not named and ADJUST.search(text) and re.search(r"调[成至到高低]|[升降亮暗].{0,3}[度点]|[开关].*它|它.*[开关]", text):
            raise Invalid("请说清楚要操作哪台设备。")
    if named or HOME.search(current):
        return "home", named
    return "web", set()


def prepare(cat, offered, history, current):
    previous = re.findall(r"(?m)^用户：(.+)$", history)
    kind, named = route(cat, current, previous)
    native = []
    if kind in NATIVE:
        native = [item for item in offered if item["function"]["name"] == kind]
        if not native:
            kind = "web"
    if kind == "web":
        recent = previous[-1] if previous else ""
        keep = (FOLLOWUP.search(intents.normalize(current)) and WEB_REQUEST.search(recent)
                and not (DIALOGUE["web_fast"] and web.public_query(current)))
        history = "最近对话历史：\n用户：" + recent if keep else ""
    elif kind == "home":
        # 给模型的设备工具已按用户点名的目标收窄，不携带网页内容或历史操作。
        history = ""
    context = [{"role": "user", "content": (history + "\n当前用户：" if history else "") + current}]
    if native:
        return context, native, {}
    if kind == "web":
        return context, web.tools() if DIALOGUE["web_search"] else [], {}
    if kind == "chat":
        return context, [], {}
    scoped = {key: entry for key, entry in cat.items() if not named or entry.parent in named}
    parents = {entry.parent for entry in scoped.values()}
    if not scoped or named - parents:
        raise Invalid("无法核对所请求的设备，请检查设备名和权限。")
    choices = choice_map(scoped)
    tools = device_tools(scoped, choices)
    if not named:
        tools.insert(0, overview_tool())
    details = inventory({name: scoped[key] for name, key in choices.items()})
    aliases = {parent: names for parent, names in DEVICES["aliases"].items() if parent in parents}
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
    async with web.connection(transport) as client:
        result = await client.post("https://api.deepseek.com/chat/completions", json=payload,
                                 headers={"Authorization": "Bearer " + key}, timeout=20)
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
