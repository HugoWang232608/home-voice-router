"""Single-speaker turn orchestration. No network transport or device IDs here."""
import asyncio
import json
import re
import uuid
import httpx

from configuration import DIALOGUE, INTENTS, PERMISSIONS, Invalid, words
from agent import intents, planner
from agent.memory import Pending, split_prompt
from agent.protocol import completion
from tools import control, discovery, web
from tools.capabilities import describe_device
from tools.mcp import MCP
from tools.overview import room_overview

STOP = re.compile(r"(?:小爱同学)?(?:嗯+|啊+|哦+|好的?)?" + words(DIALOGUE["stop"]) + r"(?:吧|啦|哈)?(?:谢谢你?)?")
OUTSIDE = re.compile(words(PERMISSIONS["outside_words"]))
NEGATIVE = re.compile(words(INTENTS["negative"]))
QUESTION = re.compile(r"""[?？“”「」"'‘’]""")


def plain(text):
    if not isinstance(text, str):
        return text
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"\*\*|__|`", "", text)
    text = re.sub(r"(?m)^\s*#{1,6}\s*", "", text)
    text = re.sub(r"(?m)^\s*[-*+•]\s+", "", text)
    return re.sub(r"\s+", " ", text).strip()


def finish(speaker):
    if not speaker:
        return completion(DIALOGUE["goodbye"])
    call = {"id": "call_" + uuid.uuid4().hex, "type": "function",
            "function": {"name": "end_conversation", "arguments": json.dumps({"reason": "explicit_stop"})}}
    return completion(None, [call])


def arguments(fun, keys):
    try:
        data = json.loads(fun.get("arguments", ""))
    except (ValueError, TypeError):
        data = None
    if not isinstance(data, dict) or set(data) != set(keys) or not all(isinstance(v, str) for v in data.values()):
        raise Invalid("工具参数有误，请换个说法。")
    return data


class Router:

    def __init__(self, cfg, transport=None):
        self.url = "http://127.0.0.1:9584" + cfg["path"]
        self.key = cfg.get("deepseek_key", "")
        self.pending = None
        self.lock = asyncio.Lock()
        self.transport = transport

    async def overview(self, kind, cat):
        return await room_overview(self.url, self.transport, kind, cat)

    async def run_plan(self, plan):
        async with httpx.AsyncClient(trust_env=False, transport=self.transport) as client:
            return completion(await control.run(MCP(self.url, client), plan))

    async def summarize(self, raw, current):
        return await planner.narrate(self.key, self.transport, current, raw)

    async def sensor_speech(self, plan, current):
        response = await self.run_plan(plan)
        raw = response["choices"][0]["message"]["content"]
        try:
            text = await self.summarize(raw, current)
        except (httpx.HTTPError, KeyError, ValueError, TypeError, IndexError):
            text = None
        return completion(plain(text) if text else raw)

    async def llm(self, messages, tools):
        return await planner.infer(self.key, self.transport, messages, tools)

    async def call_web(self, call):
        fun = call.get("function") or {}
        name = fun.get("name")
        try:
            args = json.loads(fun.get("arguments") or "{}")
        except (ValueError, TypeError):
            return {"error": "工具参数不是有效 JSON"}
        if not isinstance(args, dict):
            return {"error": "工具参数格式错误"}
        try:
            if name == "web_search":
                query = args.get("query")
                if not isinstance(query, str) or not query.strip():
                    return {"error": "搜索词不能为空"}
                return await web.search(self.key, self.transport, query.strip())
            if name == "web_fetch":
                url = args.get("url")
                if not isinstance(url, str) or not url.strip().startswith(("http://", "https://")):
                    return {"error": "链接必须以 http:// 或 https:// 开头"}
                return await web.fetch(self.key, self.transport, url.strip())
        except httpx.HTTPStatusError as exc:
            print("WEB_TOOL_ERROR", name, exc.response.status_code, flush=True)
            return {"error": "联网服务暂时不可用"}
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
            print("WEB_TOOL_ERROR", name, type(exc).__name__, flush=True)
            return {"error": "联网服务暂时不可用"}
        return {"error": "未知的联网工具"}

    async def web_loop(self, context, tools, reply):
        messages = list(context)
        for _ in range(3):
            calls = (reply or {}).get("tool_calls") or []
            if not calls:
                return reply
            names = [(c.get("function") or {}).get("name") for c in calls]
            if not any(name in planner.WEB_FUNCTIONS for name in names):
                return reply
            messages.append({"role": "assistant", "content": (reply or {}).get("content") or "",
                             "tool_calls": calls})
            for call in calls:
                if (call.get("function") or {}).get("name") in planner.WEB_FUNCTIONS:
                    result = await self.call_web(call)
                else:
                    print("WEB_MIXED_TOOL_CALLS", names, flush=True)
                    result = {"error": "本轮不能同时调用本地工具，请先根据联网结果回答，或下一步再单独调用。"}
                messages.append({"role": "tool", "tool_call_id": call.get("id", ""),
                                 "content": json.dumps(result, ensure_ascii=False)})
            reply = await self.llm(messages, tools)
        raise Invalid("联网查询步骤过多，请换个说法。")

    async def native_result(self, messages):
        self.pending = None
        last = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
        seq = messages[last:]
        if last < 0 or len(seq) != 3 or seq[1].get("role") != "assistant":
            raise Invalid("没有匹配的工具调用。")
        calls = seq[1].get("tool_calls", [])
        if (len(calls) != 1 or calls[0]["function"]["name"] not in planner.NATIVE
                or seq[2].get("tool_call_id") != calls[0]["id"]):
            raise Invalid("无法处理这个工具结果。")
        if calls[0]["function"]["name"] == "end_conversation":
            return completion(DIALOGUE["goodbye"])
        reply = await self.llm(seq, [])
        return completion(plain((reply or {}).get("content") or "没有查到结果。"))

    async def dispatch(self, plan, current, speaker, local=False):
        if all(q.op == "status" for q in plan):
            return await self.run_plan(plan)
        if NEGATIVE.search(current) or QUESTION.search(current):
            return completion("这次没有执行操作。请直接说明要改哪个设备。")
        if local and all(q.op in PERMISSIONS["immediate"].get(q.entry.parent, []) for q in plan):
            return await self.run_plan(plan)
        self.pending = Pending.propose(plan, speaker)
        return completion(self.pending.prompt)

    async def turn(self, body):
        messages = body.get("messages")
        if not messages or not isinstance(messages, list):
            raise Invalid("缺少用户输入。")
        if messages[-1].get("role") == "tool":
            return await self.native_result(messages)

        current, history = split_prompt(messages)
        s = intents.normalize(current)
        pending, self.pending = self.pending, None
        native = [t for t in (body.get("tools") or []) if t.get("type") == "function"
                and t.get("function", {}).get("name") in planner.NATIVE]
        speaker = any(t["function"]["name"] == "end_conversation" for t in native)
        literal = re.sub(r"[\s，,。.!！?？、…~～；;：:]", "", current)
        if STOP.fullmatch(literal):
            return finish(speaker)
        if s in DIALOGUE["cancel"]:
            return completion(DIALOGUE["cancelled"])
        if literal == DIALOGUE["confirm"] and not QUESTION.search(current):
            if pending and pending.valid(history):
                return await self.run_plan(pending.plan)
            return completion("没有待确认的操作，或者已经超时。")
        if OUTSIDE.search(current) or OUTSIDE.search(s):
            return completion("语音助手只管理家里的设备。")
        try:
            cat = discovery.catalog()
        except Invalid:
            cat = {}
        if cat:
            info = intents.device_question(s, history, cat)
            if isinstance(info, str):
                return completion(info)
            if info:
                return await self.dispatch(info, current, speaker, local=True)
        kind = intents.room_question(s)
        if kind:
            return completion(await self.overview(kind, cat))
        if cat:
            plan = intents.direct(s, cat)
            if plan:
                if intents.sensor_rule(s):
                    return await self.sensor_speech(plan, current)
                return await self.dispatch(plan, current, speaker, local=True)
        if not self.key:
            return completion("未命中本地规则，目前还没有启用大模型。" if cat else discovery.SCOPE_ERROR)
        context, tools, choices = planner.prepare(cat, native, history, current)
        reply = await self.llm(context, tools)
        reply = await self.web_loop(context, tools, reply or {})
        calls = reply.get("tool_calls") or []
        if not calls:
            return completion(plain(reply.get("content") or "请再说一次。"))
        if len(calls) != 1:
            raise Invalid("一次只接受一个计划，请分开说。")
        fun = calls[0]["function"]
        name = fun["name"]
        if name in {t["function"]["name"] for t in native}:
            return completion(None, calls)
        if not cat:
            raise Invalid(discovery.SCOPE_ERROR)
        if name == "device_info":
            args = arguments(fun, ["kind", "device"])
            if args["kind"] not in ("read", "control"):
                raise Invalid("请说出要了解的设备名称。")
            return completion(describe_device(args["device"], args["kind"], cat))
        if name == "room_overview":
            kind = arguments(fun, ["kind"])["kind"]
            if kind not in INTENTS["overview"]:
                raise Invalid("没听清是要查设备清单还是开关状态。")
            return completion(await self.overview(kind, cat))
        if name != "room_plan":
            raise Invalid("这不在家里允许的操作范围内。")
        try:
            plan = planner.model_plan(fun["arguments"], cat, choices)
        except (json.JSONDecodeError, TypeError):
            raise Invalid("没能读懂操作参数，请换个说法。") from None
        return await self.dispatch(plan, current, speaker)
