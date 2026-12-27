"""Run the same router on one sentence with no network credentials or device calls."""
import httpx
from agent.router import Router
from tools.control import PlanResult
from configuration import DIALOGUE, Invalid
from tools.web import public_query


class Preview(Router):
    preview = True

    def __init__(self):
        def blocked(request):
            raise RuntimeError("预览禁止网络请求")

        super().__init__({"path": "/preview", "deepseek_key": "preview"}, httpx.MockTransport(blocked))

    async def execute_plan(self, plan):
        if all(q.op == "status" for q in plan):
            return PlanResult("本地只读查询 → " + "、".join(q.entry.title for q in plan))
        return PlanResult("本地操作预览 → " + "、".join(q.label() for q in plan))

    async def summarize(self, raw, current):
        return raw

    async def overview(self, kind, cat):
        if kind in ("list", "control", "fragment") or not cat:
            return await super().overview(kind, cat)
        return "本地设备总览 → " + kind

    async def llm(self, messages, tools):
        names = [t["function"]["name"] if t.get("type") == "function" else t.get("type", "unknown")
                 for t in tools]
        if names and names[0] in ("get_weather", "get_current_time"):
            return {"content": "交给模型判断，音箱声明该工具时使用 " + names[0]}
        if "web_search" in names and DIALOGUE["web_fast"] and public_query(messages[-1]["content"]):
            return {"content": "直接联网预览 → web_search 后由模型总结，不开放家居工具"}
        return {"content": "交给模型判断，" + ("可用工具 " + "、".join(names) if names else "本轮无工具")}


async def explain(text):
    try:
        native = [{"type": "function", "function": {"name": name}} for name in ("get_weather", "get_current_time")]
        response = await Preview().turn({"messages": [{"role": "user", "content": text}], "tools": native})
        return response["choices"][0]["message"]["content"]
    except Invalid as exc:
        return str(exc)
