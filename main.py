"""仅在回环地址或私有局域网地址启动服务。"""
import asyncio
from contextlib import asynccontextmanager, suppress
import ipaddress
import os
import secrets
import sqlite3
import re
import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from agent.router import Busy, Router
from agent import preferences
from agent.scheduler import DATABASE, Store, Scheduler, read_tasks
from agent.timing import mark, select, trace
from agent.protocol import completion
from configuration import DIALOGUE, Invalid
from settings import load_settings


def make_app(cfg, transport=None, *, schedule_path=None, memory_path=None):
    router = Router(cfg, transport)

    @asynccontextmanager
    async def lifespan(app):
        worker = None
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

    @app.post("/v1/chat/completions")

    async def chat(request: Request):
        headers = request.headers
        if "origin" in headers or not secrets.compare_digest(
             headers.get('authorization', '').encode(), ("Bearer " + cfg["token"]).encode()):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        n = headers.get('content-length', '')
        if not re.fullmatch(r"\d{1,6}", n) or int(n) > 256*1024 or "transfer-encoding" in headers:
            return JSONResponse({"error": "Body size"}, status_code=413)
        try:
            body = await request.json()
            if body.get("stream"):
                return JSONResponse({"error": "Use stream=false"}, status_code=400)
            with trace():
                try:
                    return await asyncio.wait_for(router.turn(body), 24)
                except Busy:
                    select("busy")
                    mark("busy", "admission")
                    return JSONResponse({"error": "Busy"}, status_code=429)
        except Invalid as e:
            return completion(str(e))
        except (httpx.HTTPError, KeyError, ValueError, IndexError, AttributeError, TypeError, TimeoutError) as e:
            print("请求异常", type(e).__name__, getattr(getattr(e, 'response', None), 'status_code', ''), flush=True)
            return completion("本次请求未能确认结果。")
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
    uvicorn.run(make_app(cfg, schedule_path=DATABASE, memory_path=preferences.DATABASE),
                host=host, port=8770, access_log=False, proxy_headers=False)

if __name__ == "__main__":
    main()
