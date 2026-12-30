"""仅在回环地址或私有局域网地址启动服务。"""
import asyncio
from contextlib import asynccontextmanager, suppress
import ipaddress
import os
import secrets
import sqlite3
import re
import time
import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from agent.router import Busy, Router
from agent import music, preferences
from agent.scheduler import DATABASE, Store, Scheduler, read_tasks
from agent.timing import active, mark, select, trace
from agent.memory import split_prompt
from agent.protocol import completion
from configuration import DIALOGUE, Invalid
from settings import load_settings
from voice_history import History, fingerprint, valid_report


async def remember(history, operation, *args, **kwargs):
    """存储故障不改变语音请求的返回值，不打印对话或数据库错误详情。"""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(getattr(history, operation), *args, **kwargs), 0.15)
    except Exception as exc:
        print("HISTORY_ERROR", operation, type(exc).__name__, flush=True)


async def prune_history(history):
    while True:
        await remember(history, "prune")
        await asyncio.sleep(3600)


def current_turn(body):
    # 原生工具的回传必须对应此前的调用。绝不记录打包的历史、工具输入或返回值。
    try:
        messages = body["messages"]
        if not isinstance(messages, list) or not messages:
            return "", ""
        call = ""
        if messages[-1].get("role") == "tool":
            call = messages[-1].get("tool_call_id")
            if (not isinstance(call, str) or not call or len(messages) < 3
                    or messages[-2].get("role") != "assistant"
                    or messages[-2]["tool_calls"][0]["id"] != call):
                return "", ""
            messages = messages[:-2]
        return split_prompt(messages[-1:])[0], call
    except (KeyError, IndexError, TypeError, AttributeError, ValueError):
        return "", ""


async def finish_turn(history, turn, peer, current, reply, stats, elapsed):
    if turn is None:
        return
    try:
        route, outcome = stats.route, stats.outcome
        answer, state, link = "", "failed", None
        if isinstance(reply, dict):
            message = reply["choices"][0]["message"]
            calls = message.get("tool_calls")
            if calls:
                call = calls[0]
                state = "ended" if call["function"]["name"] == "end_conversation" else "native"
                if call.get("id"):
                    link = fingerprint(peer, current, call["id"])
            else:
                answer = message.get("content") or ""
                state = "failed" if outcome in ("failed", "timeout", "cancelled") and not answer else "done"
        elif outcome == "busy":
            state = "busy"
        await remember(history, "finish", turn, answer, route, outcome, elapsed, state,
                       next_link=link, durations=stats.durations())
    except Exception as exc:
        print("HISTORY_ERROR finish", type(exc).__name__, flush=True)


def make_app(cfg, transport=None, *, schedule_path=None, memory_path=None, history=None):
    router = Router(cfg, transport)

    @asynccontextmanager
    async def lifespan(app):
        worker = None
        cleanup = asyncio.create_task(prune_history(history)) if history is not None else None
        router.cloud = httpx.AsyncClient(trust_env=False, transport=transport,
                                         limits=httpx.Limits(max_connections=4, max_keepalive_connections=2,
                                                             keepalive_expiry=25))
        if schedule_path is not None:
            try:
                router.scheduler = Scheduler(Store(schedule_path), router.run_scheduled, router.device_lock)
                worker = asyncio.create_task(router.scheduler.run())
            except (OSError, sqlite3.Error) as exc:
                print("SCHEDULE_DISABLED", type(exc).__name__, flush=True)
        if memory_path is not None and DIALOGUE["local_memory"]:
            try:
                router.preferences = preferences.Store(memory_path)
            except (OSError, sqlite3.Error) as exc:
                print("MEMORY_DISABLED", type(exc).__name__, flush=True)
        try:
            yield
        finally:
            if cleanup is not None:
                cleanup.cancel()
                with suppress(asyncio.CancelledError):
                    await cleanup
            if router.preferences is not None:
                router.preferences.close()
                router.preferences = None
            await router.cloud.aclose()
            router.cloud = None
            if worker is not None:
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker
                router.scheduler.store.close()
                router.scheduler = None

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.router = router

    def reject(request: Request, limit):
        headers = request.headers
        if "origin" in headers or not secrets.compare_digest(
             headers.get('authorization', '').encode(), ("Bearer " + cfg["token"]).encode()):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        n = headers.get('content-length', '')
        if not re.fullmatch(r"[0-9]{1,6}", n) or not 0 < int(n) <= limit or "transfer-encoding" in headers:
            return JSONResponse({"error": "Body size"}, status_code=413)

    def internal(request, *, body=False):
        headers = request.headers
        bind = os.getenv("HOME_VOICE_ROUTER_BIND", "127.0.0.1")
        peer = request.client.host if request.client else ""
        if peer not in {"127.0.0.1", "::1"} and (peer != bind or request.scope.get("server") != (bind, 8770)):
            return JSONResponse({"error": "Forbidden"}, status_code=403)
        if any(k == "forwarded" or k.startswith("x-forwarded-") for k in headers):
            return JSONResponse({"error": "Forbidden"}, status_code=403)
        if "origin" in headers or request.scope["query_string"]:
            return JSONResponse({"error": "Forbidden"}, status_code=403)
        if len(headers.getlist("authorization")) != 1 or not secrets.compare_digest(
                headers.get("authorization", "").encode(), ("Bearer " + cfg["token"]).encode()):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        if "transfer-encoding" in headers:
            return JSONResponse({"error": "Body size"}, status_code=413)
        if body:
            size = headers.get("content-length", "")
            if (len(headers.getlist("content-length")) != 1 or not re.fullmatch(r"[0-9]{1,6}", size)
                    or not 0 < int(size) <= 4096):
                return JSONResponse({"error": "Body size"}, status_code=413)
        elif "content-length" in headers:
            return JSONResponse({"error": "Body size"}, status_code=413)
        return None

    @app.post("/v1/playback")
    async def playback(request: Request):
        # Input-only, fixed schema. Never dispatch a chat or a device operation from here.
        error = reject(request, 1024)
        if error is not None:
            return error
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return Response(status_code=415)
        try:
            event = await request.json()
        except (ValueError, RecursionError):
            return Response(status_code=400)
        if not valid_report(event):
            return Response(status_code=400)
        if history is not None and request.client:
            await remember(history, "playback", request.client.host, event)
        # The speaker cannot enumerate saved turns, infer recording settings or read history.
        return Response(status_code=204)

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        error = reject(request, 256*1024)
        if error is not None:
            return error
        arrived, start = time.time(), time.perf_counter()
        turn = reply = stats = None
        peer = request.client.host if request.client else ""
        try:
            body = await request.json()
            if body.get("stream"):
                return JSONResponse({"error": "Use stream=false"}, status_code=400)
            if history is not None:
                current, call = current_turn(body)
                if current:
                    turn = await remember(history, "begin", peer, current, call=call, started=arrived,
                                          turn_id=request.headers.get("x-xiaoai-turn"))
            with trace():
                stats = active.get()
                try:
                    reply = await asyncio.wait_for(router.turn(body), 24)
                except Busy:
                    select("busy")
                    mark("busy", "admission")
                    reply = JSONResponse({"error": "Busy"}, status_code=429)
        except Invalid as e:
            reply = completion(str(e))
        except (httpx.HTTPError, KeyError, ValueError, IndexError, AttributeError, TypeError, TimeoutError) as e:
            print("请求异常", type(e).__name__, getattr(getattr(e, 'response', None), 'status_code', ''), flush=True)
            reply = completion("本次请求未能确认结果。")
        finally:
            if turn is not None and stats is not None:
                await finish_turn(history, turn, peer, current, reply, stats,
                                  round((time.perf_counter() - start)*1000))
        return reply

    @app.get("/v1/music/status")
    async def music_status(request: Request):
        error = internal(request)
        if error is not None:
            return error
        # 页面轮询不参与语音计时、历史或设备写入队列。
        return await music.status(router)

    async def music_body(request, validate):
        error = internal(request, body=True)
        if error is not None:
            return error
        if (len(request.headers.getlist("content-type")) != 1 or
                request.headers["content-type"].split(";")[0].strip().lower() != "application/json"):
            return Response(status_code=415)
        try:
            return validate(await request.json())
        except (ValueError, RecursionError):
            return Response(status_code=400)

    @app.post("/v1/music/library")
    async def music_library(request: Request):
        params = await music_body(request, music.search_params)
        if isinstance(params, Response):
            return params
        try:
            return await asyncio.to_thread(music.library, *params)
        except Invalid:
            return Response(status_code=503)

    @app.post("/v1/music/action")
    async def music_action(request: Request):
        body = await music_body(request, music.action_params)
        if isinstance(body, Response):
            return body
        return {"outcome": await music.perform(router, body)}

    return app


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Home Voice Router")
    parser.add_argument("--check", action="store_true", help="校验本地权限、快捷绑定及传感器组合")
    parser.add_argument("--list", action="store_true", help="列出可用设备、实体名和操作")
    parser.add_argument("--schedules", action="store_true", help="只读列出尚未触发的定时任务")
    parser.add_argument("--explain", metavar="语句", help="只查看单句如何路由，不调用模型或操作设备")
    args = parser.parse_args()
    if args.schedules:
        try:
            tasks = read_tasks(DATABASE)
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise SystemExit("定时任务读取失败，请检查数据库。") from exc
        for task in tasks:
            print(task.description, "下次", task.when.at.isoformat())
        if not tasks:
            print("目前没有定时任务。")
        return
    if args.explain is not None:
        from agent.preview import explain
        print(asyncio.run(explain(args.explain)))
        return
    if args.check or args.list:
        from tools.discovery import catalog
        from policy.validator import operations
        from configuration import IDS, INTENTS, PERMISSIONS
        from agent.intents import sensor_plan
        try:
            cat = catalog()
        except Invalid as exc:
            raise SystemExit(str(exc)) from None
        print(PERMISSIONS["area_name"], len({e.owner for e in cat.values()}), "台设备，", len(cat), "个实体，", sum(bool(operations(e)) for e in cat.values()), "个有控制接口。")
        missing = set(IDS)-set(cat)
        if missing:
            print("未开放的快捷绑定", sorted(missing))
        failed = bool(missing)
        if args.check:
            for name, rule in INTENTS["sensor_queries"].items():
                try:
                    plan = sensor_plan(rule, cat)
                except Invalid as exc:
                    print(f"传感器组合「{name}」异常，{exc}")
                    failed = True
                else:
                    print(f"传感器组合「{name}」已匹配 {len(plan)} 项")
        if args.list:
            for e in sorted(cat.values(), key=lambda e: e.title):
                print(e.parent, "|", e.name, "|", e.eid, "|", ", ".join(operations(e)) or "只读")
        if args.check and failed:
            raise SystemExit("配置自检失败，请用 --list 核对设备名、字段和可见范围。")
        return
    try:
        cfg = load_settings()
    except FileNotFoundError:
        raise SystemExit("请先运行 python settings.py")
    host = os.getenv("HOME_VOICE_ROUTER_BIND", "127.0.0.1")
    addr = ipaddress.IPv4Address(host)
    if not (addr.is_loopback or any(addr in ipaddress.ip_network(net) for net in
                                   ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"])):
        raise SystemExit("请指定本机内网 IPv4 或 127.0.0.1")
    print("Home Voice Router | 本地规则开启 | DeepSeek " + ("已配置" if cfg["deepseek_key"] else "关闭"), flush=True)
    uvicorn.run(make_app(cfg, schedule_path=DATABASE, memory_path=preferences.DATABASE, history=History()),
                host=host, port=8770, access_log=False, proxy_headers=False)

if __name__ == "__main__":
    main()
