"""Run the same router on one sentence with no network credentials or device calls."""
import httpx
from agent.router import Router
from agent.protocol import completion
from configuration import Invalid


class Preview(Router):
    def __init__(self):
        def blocked(request):
            raise RuntimeError("预览禁止网络请求")

        super().__init__({"path": "/preview", "deepseek_key": "preview"}, httpx.MockTransport(blocked))

    async def run_plan(self, plan):
        if all(q.op == "status" for q in plan):
            return completion("本地只读查询 → " + "、".join(q.entry.title for q in plan))
        return completion("本地操作预览 → " + "、".join(q.label() for q in plan))

    async def summarize(self, raw, current):
        return raw

    async def overview(self, kind, cat):
        if kind in ("list", "control", "fragment") or not cat:
            return await super().overview(kind, cat)
        return "本地设备总览 → " + kind

    async def llm(self, messages, tools):
        names = [t["function"]["name"] if t.get("type") == "function" else t.get("type", "unknown")
                 for t in tools]
        return {"content": "交给模型判断，可用工具 " + "、".join(names)}


async def explain(text):
    try:
        response = await Preview().turn({"messages": [{"role":"user","content":text}]})
        return response["choices"][0]["message"]["content"]
    except Invalid as exc:
        return str(exc)

