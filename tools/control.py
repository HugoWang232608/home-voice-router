"""逐项复核实体，写入不重试，任一写入结果不明就停止。"""
import httpx
from configuration import Invalid
from tools import discovery as area
from tools.mcp import Failure
from tools.query import report, state


async def run(mcp, plan):
    # Fresh resolution before every call, including previous fast paths and delayed confirmations.

    async def once(q):
        fresh = area.catalog().get(q.device)
        if fresh != q.entry:
            raise Invalid("实体归属或权限已变化，已停止。")
        if q.op == "status":
            return report(q, await state(mcp, fresh))
        await mcp.write(q)
        return "已发送指令，" + q.label()
    results = []
    for q in plan:
        try:
            results.append(await once(q))
        except Invalid as exc:
            results.append(str(exc).rstrip("。"))
            break
        except (Failure, httpx.HTTPError, ValueError, KeyError, AttributeError, IndexError, TypeError, TimeoutError, StopAsyncIteration):
            if q.op == "status":
                results.append(q.entry.title + "暂时查不到")
            else:
                results.append(q.entry.title + "的结果未确认，已停止后续操作")
                break
    return "。".join(results) + "。"
