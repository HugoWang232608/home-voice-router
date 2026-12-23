"""仅在回环地址或私有局域网地址启动服务。"""
import asyncio
import ipaddress
import os
import secrets
import re
import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from agent.router import Router
from agent.protocol import completion
from configuration import Invalid
from settings import load_settings


def make_app(cfg, transport=None):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    router = Router(cfg, transport)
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
        if router.lock.locked():
            return JSONResponse({"error": "Busy"}, status_code=429)
        async with router.lock:
            try:
                body = await request.json()
                if body.get("stream"):
                    return JSONResponse({"error": "Use stream=false"}, status_code=400)
                return await asyncio.wait_for(router.turn(body), 24)
            except Invalid as e:
                return completion(str(e))
            except (httpx.HTTPError, KeyError, ValueError, IndexError, AttributeError, TypeError, TimeoutError) as e:
                print("请求异常", type(e).__name__, getattr(getattr(e, 'response', None), 'status_code', ''), flush=True)
                return completion("本次请求未能确认结果。")
    return app


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Home Voice Router")
    parser.add_argument("--check", action="store_true", help="只校验本地配置和权限快照")
    parser.add_argument("--list", action="store_true", help="列出可用设备、实体名和操作")
    parser.add_argument("--explain", metavar="语句", help="只查看单句如何路由，不调用模型或操作设备")
    args = parser.parse_args()
    if args.explain is not None:
        from agent.preview import explain
        print(asyncio.run(explain(args.explain)))
        return
    if args.check or args.list:
        from tools.discovery import catalog
        from policy.validator import operations
        from configuration import IDS, PERMISSIONS
        try:
            cat = catalog()
        except Invalid as exc:
            raise SystemExit(str(exc)) from None
        print(PERMISSIONS["area_name"], len({e.owner for e in cat.values()}), "台设备，", len(cat), "个实体，", sum(bool(operations(e)) for e in cat.values()), "个有控制接口。")
        missing = set(IDS)-set(cat)
        if missing:
            print("未开放的快捷绑定", sorted(missing))
        if args.list:
            for e in sorted(cat.values(), key=lambda e: e.title):
                print(e.parent, "|", e.name, "|", e.eid, "|", ", ".join(operations(e)) or "只读")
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
    uvicorn.run(make_app(cfg), host=host, port=8770, access_log=False, proxy_headers=False)

if __name__ == "__main__":
    main()
