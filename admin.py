"""本机控制台加独立的局域网 HTTPS 入口。两个入口共享业务校验和写入锁。"""
import asyncio
from contextlib import asynccontextmanager, suppress
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import time

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

import admin_asr
import admin_audio
import admin_metrics
import admin_mobile as lan
import admin_music
import admin_settings
from admin_data import AdminData
from agent import music
from agent.preview import explain
from configuration import DIALOGUE, Invalid, PERMISSIONS
from policy.validator import LABELS, operations
from tools import discovery
from voice_history import History

HOST = "127.0.0.1"
PORT = 8771
STATIC = Path(__file__).parent / "web_admin"
PUBLIC = {"pair.js", "style.css", "logo.svg"}
FILES = PUBLIC | {"app.js", "asr.js", "history.js", "music.js", "recorder.js", "icons.js", "speaker.svg", "down.svg"}
SECURITY = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": ("default-src 'none'; script-src 'self'; style-src 'self'; "
                                "img-src 'self'; connect-src 'self'; base-uri 'none'; "
                                "frame-ancestors 'none'; form-action 'none'; object-src 'none'"),
}


def owner_connection(source_port):
    # 只检查浏览器到本机端口的那一端，不能用服务自身的 UID 为对端背书。
    try:
        check = subprocess.run(
            [admin_metrics.LSOF, "-nP", "-a", "-u", str(os.getuid()), f"-iTCP:{PORT}",
             "-sTCP:ESTABLISHED", "-Fn"], capture_output=True, text=True, timeout=3)
        return (check.returncode == 0 and
                f"n{HOST}:{source_port}->{HOST}:{PORT}" in check.stdout.splitlines())
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return False


def devices():
    """只显示已有权限下的设备名、类型和功能，不返回标识、地址或设备状态。"""
    groups = {}
    for item in discovery.catalog().values():
        group = groups.setdefault(item.parent, [])
        group.append({"name": item.name, "domain": item.domain,
                      "ops": [LABELS.get(op, op) for op in operations(item)]})
    return [{"name": name, "items": sorted(items, key=lambda row: (not row["ops"], row["name"]))}
            for name, items in sorted(groups.items())]


def dashboard(data):
    result = {"services": admin_metrics.services(), "area": PERMISSIONS["area_name"],
              "ts": int(time.time()), "model": DIALOGUE["model"], "metrics": admin_metrics.metrics()}
    try:
        entries = discovery.catalog()
        result.update(devices=len({e.owner for e in entries.values()}), entities=len(entries))
    except Invalid:
        result.update(devices=None, entities=None)
    try:
        result["tasks"] = len(data.tasks())
    except Exception:
        result["tasks"] = None
    return result


def problem(message, status=400):
    return JSONResponse({"error": message}, status_code=status, headers=SECURITY)


def check_memory():
    if not admin_settings.snapshot()["values"]["local_memory"] or not DIALOGUE["local_memory"]:
        raise Invalid("本机记忆已关闭，请检查系统设置。")


def make_app(data=None, *, mobile=None, history=None):
    @asynccontextmanager
    async def lifespan(app):
        if mobile is None:
            yield
            return
        mobile.app = app
        watcher = asyncio.create_task(mobile.watch())
        try:
            yield
        finally:
            watcher.cancel()
            with suppress(asyncio.CancelledError):
                await watcher

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False,
                  lifespan=lifespan)
    data = data or AdminData()
    if history is None:
        history = History()
    tokens = {}
    lock = asyncio.Lock()
    testing = asyncio.Lock()
    post_fields = {"asr": {"provider", "fallback", "fallback_provider", "revision", "consent"},
                   "preview": {"text", "previous"}, "tasks/preview": {"text"},
                   "tasks/create": {"text", "revision"}, "tasks/cancel": {"id", "due"},
                   "memory/save": {"slot", "value", "revision"}, "memory/forget": {"slot", "revision"},
                   "history/clear": set(), "history/remove": {"id"}, "history/toggle": {"enabled"},
                   "music/search": {"playlist", "query"}, "music/action": {"action", "revision"},
                   "settings": {"values", "revision"}, "restart": {"target"},
                   "mobile/code": set(), "mobile/revoke": set(), "mobile/toggle": {"enabled"},
                   "mobile/rename": {"id", "name"}, "mobile/remove": {"id"}, "logout": set()}

    def asr_data():
        return {**admin_asr.snapshot(), "ts": int(time.time()), "records": admin_metrics.metrics()["asr"]}

    readers = {"asr": asr_data, "history": history.snapshot,
               "overview": lambda: dashboard(data), "devices": devices, "tasks": data.tasks,
               "music": admin_music.status, "memory": data.memory, "logs": admin_metrics.metrics,
               "settings": admin_settings.snapshot}

    @app.middleware("http")
    async def guard(request: Request, call_next):
        host = request.headers.get("host", "")
        origin = request.headers.get("origin")
        path = request.scope["path"]
        remote = request.scope["scheme"] == "https"
        request.state.mobile = remote
        source = request.client.host if request.client else ""
        expected = lan.ORIGIN if remote else "http://" + host
        if (request.method not in ("GET", "POST") or request.scope["query_string"] or
                len(request.headers.getlist("host")) != 1 or len(request.headers.getlist("origin")) > 1 or
                (origin is not None and origin != expected)):
            return problem("仅限同源访问。", 403)
        if remote:
            if (not mobile or not mobile.online or not lan.permitted(source)
                    or host != f"{lan.HOST}:{lan.PORT}"
                    or request.scope.get("server") != (lan.HOST, lan.PORT)
                    or path.startswith("/api/mobile") or path == "/assets/phone-qr.svg"):
                return problem("不允许通过此入口访问。", 403)
            try:
                request.state.login = mobile.login(request.cookies.get(lan.COOKIE))
            except Invalid:
                return problem("暂时无法核实手机授权，请在本机检查管理后台。", 503)
            if (not request.state.login and path.startswith("/assets/")
                    and path.removeprefix("/assets/") not in PUBLIC):
                return problem("请先配对。", 401)
        elif (source != HOST or host not in (f"{HOST}:{PORT}", f"localhost:{PORT}")
              or path in ("/pair", "/api/logout")):
            return problem("仅限本机同源访问。", 403)
        if path.startswith("/api/") or request.method == "POST":
            token = request.headers.get("x-xiaoai-session", "")
            if remote:
                auth = request.state.login
                valid = path == "/pair" or (auth and token.isascii() and secrets.compare_digest(auth.csrf, token))
            else:
                valid = tokens.get(token, 0) > time.monotonic()
            if not valid:
                return problem("页面会话已失效，请重新加载。", 401)
            if request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
                return problem("仅限同源访问。", 403)
            if request.method == "POST":
                audio = path == "/api/asr/test"
                mime = "audio/wav" if audio else "application/json"
                if (origin != expected or len(request.headers.getlist("content-type")) != 1
                        or request.headers["content-type"].split(";")[0] != mime):
                    return problem("请求来源或类型不符。", 403)
                size = request.headers.get("content-length", "")
                limit = admin_audio.MAX_BYTES if audio else 4096
                if (len(request.headers.getlist("content-length")) != 1 or not re.fullmatch(r"[0-9]{1,6}", size)
                        or int(size) > limit or "transfer-encoding" in request.headers):
                    return problem("请求过长。", 413)
        try:
            response = await call_next(request)
        except Invalid as exc:
            return problem(str(exc))
        except Exception as exc:
            # 只打印类型。请求、目录和数据库错误可能包含隐私信息。
            print("ADMIN_ERROR", type(exc).__name__, flush=True)
            return problem("暂时无法读取或保存，请刷新后核对。", 503)
        response.headers.update(SECURITY)
        return response

    @app.get("/")
    async def index(request: Request):
        template = STATIC / "index.html"
        if request.state.mobile:
            if not request.state.login:
                return HTMLResponse((STATIC / "pair.html").read_text("utf-8"))
            return HTMLResponse(template.read_text("utf-8").replace("@ACCESS@", "mobile")
                                .replace("@SESSION@", request.state.login.csrf))
        if not await asyncio.to_thread(owner_connection, request.client.port):
            return problem("未能核实当前用户。请确认已安装 lsof 并在本机浏览器中直连 127.0.0.1。", 403)
        now = time.monotonic()
        for key in list(tokens):
            if tokens[key] <= now:
                del tokens[key]
        if len(tokens) >= 32:
            del tokens[next(iter(tokens))]
        token = secrets.token_urlsafe(32)
        tokens[token] = now + 8 * 3600
        return HTMLResponse(template.read_text("utf-8").replace("@ACCESS@", "local").replace("@SESSION@", token))

    @app.post("/pair")
    async def pair(request: Request):
        try:
            body = await request.json()
        except (ValueError, RecursionError):
            return problem("配对请求格式错误。")
        if type(body) is not dict or set(body) != {"code"}:
            return problem("请输入配对码。")
        cookie = mobile.pair(body["code"], request.cookies.get(lan.COOKIE), request.headers.get("user-agent", ""))
        response = JSONResponse({"ok": True})
        response.set_cookie(lan.COOKIE, cookie, max_age=lan.SESSION_TTL,
                            path="/", secure=True, httponly=True, samesite="strict")
        return response

    @app.get("/assets/{name}")
    def asset(name: str, request: Request):
        if name == "phone-qr.svg" and mobile and mobile.online:
            if not owner_connection(request.client.port):
                return problem("仅限当前用户访问。", 403)
            image = lan.qr_image()
            if image:
                return Response(image, media_type="image/svg+xml")
        if name not in FILES:
            return problem("资源不存在。", 404)
        return FileResponse(STATIC / name)

    def revoked(request):
        # Router 重启等慢操作可能让读写排队，取得管理锁后再核实本次授权。
        return request.state.mobile and mobile.login(request.cookies.get(lan.COOKIE)) != request.state.login

    async def music_read(request, reader, *args):
        # 查询播放器期间可以撤销手机授权，无需等待管理写入锁。
        if revoked(request):
            return problem("手机授权已失效，请重新配对。", 401)
        result = await asyncio.to_thread(reader, *args)
        if revoked(request):
            return problem("手机授权已失效，请重新配对。", 401)
        return result

    async def history_access(method, *args, write=False):
        # 记录内容只从专用读取接口返回。存储异常也可能包含原文或路径。
        try:
            result = await asyncio.to_thread(method, *args)
        except (ValueError, OSError, sqlite3.Error):
            return problem("暂时无法访问对话记录，请稍后再试。", 503)
        return {"ok": True} if write else result

    @app.get("/api/{name}")
    async def read(name: str, request: Request):
        if name == "mobile" and mobile:
            return mobile.status()
        if name not in readers:
            return problem("接口不存在。", 404)
        if name == "music":
            return await music_read(request, readers[name])
        if name in ("settings", "memory", "asr", "history"):
            async with lock:
                if revoked(request):
                    return problem("手机授权已失效，请重新配对。", 401)
                if name == "history":
                    result = await history_access(readers[name])
                    if revoked(request):
                        return problem("手机授权已失效，请重新配对。", 401)
                    return result
                if name == "memory":
                    await asyncio.to_thread(check_memory)
                return await asyncio.to_thread(readers[name])
        return await asyncio.to_thread(readers[name])

    @app.post("/api/asr/test")
    async def test_asr(request: Request):
        modes = request.headers.getlist("x-xiaoai-audio")
        if modes not in (["local"], ["deepseek-once"]):
            return problem("请选择本机测试或确认本次在线对比。")
        if testing.locked():
            return problem("另一段录音正在测试，请稍后再试。", 429)
        async with testing:
            raw = bytearray()
            async with asyncio.timeout(12):
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > admin_audio.MAX_BYTES:
                        return problem("录音过长。", 413)
                    raw.extend(chunk)
            if len(raw) != int(request.headers["content-length"]):
                return problem("音频不完整，请重新录音。")
            if revoked(request):
                return problem("手机授权已失效，请重新配对。", 401)
            result = await asyncio.to_thread(admin_audio.recognize, bytes(raw), modes == ["deepseek-once"])
            if revoked(request):
                return problem("手机授权已失效，请重新配对。", 401)
            return result

    @app.post("/api/{action:path}")
    async def submit(action: str, request: Request):
        if action not in post_fields:
            return problem("接口不存在。", 404)
        try:
            body = await request.json()
        except (ValueError, RecursionError):
            return problem("请求格式错误。")
        fields = post_fields[action]
        if action == "asr" and type(body) is dict and "slow_fallback" in body:
            fields = fields | {"slow_fallback"}
        if action == "music/search" and type(body) is dict and "page" in body:
            fields = fields | {"page"}
        if action == "music/action" and type(body) is dict:
            if body.get("action") == "track":
                fields = fields | {"playlist", "selection"}
            elif body.get("action") == "random":
                fields = fields | {"playlist"}
        if type(body) is not dict or body.keys() != fields:
            return problem("请求字段不匹配。")
        if action.startswith("mobile/"):
            if not mobile or request.state.mobile:
                return problem("仅限本机访问。", 403)
            if action == "mobile/code":
                return mobile.issue()
            if action == "mobile/toggle":
                return await mobile.set_enabled(body["enabled"])
            if action == "mobile/rename":
                return mobile.edit(body["id"], name=body["name"])
            if action == "mobile/remove":
                return mobile.edit(body["id"], remove=True)
            mobile.revoke()
            return mobile.status()
        if action == "logout":
            mobile.store.logout(request.cookies.get(lan.COOKIE))
            response = JSONResponse({"ok": True})
            response.delete_cookie(lan.COOKIE, path="/", secure=True, httponly=True, samesite="strict")
            return response
        if action == "preview":
            if any(type(s) is not str or len(s) > 180 or len(s.splitlines()) > 1 or "最近对话历史" in s
                   for s in body.values()) or not body["text"].strip():
                return problem("请输入不超过 180 字的单句指令。")
            text, prior = body["text"].strip(), body["previous"].strip()
            if prior:
                text = f"最近对话历史：\n用户：{prior}\n当前用户：{text}"
            return {"answer": await explain(text)}
        if action == "music/search":
            return await music_read(request, admin_music.search, *music.search_params(body))
        if action == "music/action":
            music.action_params(body)
            if lock.locked():
                return {"outcome": "busy"}
        async with lock:
            if revoked(request):
                return problem("手机授权已失效，请重新配对。", 401)
            if action == "music/action":
                return await asyncio.to_thread(admin_music.action, body)
            if action.startswith("memory/"):
                await asyncio.to_thread(check_memory)
            if action == "history/clear":
                return await history_access(history.clear, write=True)
            if action == "history/remove":
                if type(body["id"]) is not int or not 0 < body["id"] < 2**63:
                    return problem("对话记录编号无效。")
                return await history_access(history.remove, body["id"], write=True)
            if action == "history/toggle":
                if type(body["enabled"]) is not bool:
                    return problem("请选择是否记录对话。")
                return await history_access(history.toggle, body["enabled"], write=True)
            if action == "tasks/preview":
                return await data.preview_task(body["text"])
            if action == "tasks/create":
                return await data.create_task(body["text"], body["revision"])
            if action == "tasks/cancel":
                await asyncio.to_thread(data.cancel_task, body["id"], body["due"])
            elif action == "memory/save":
                await asyncio.to_thread(data.save, **body)
            elif action == "memory/forget":
                await asyncio.to_thread(data.forget, **body)
            elif action == "asr":
                return await asyncio.to_thread(admin_asr.apply, **body)
            elif action == "settings":
                return await asyncio.to_thread(admin_settings.apply, **body)
            elif action == "restart":
                if body["target"] != "router":
                    return problem("只支持重启 Router。")
                return await asyncio.to_thread(admin_settings.restart)
            return {"ok": True}
    return app


if __name__ == "__main__":
    os.umask(0o077)
    uvicorn.run(make_app(mobile=lan.Mobile()), host=HOST, port=PORT, access_log=False, proxy_headers=False,
                server_header=False, limit_concurrency=32, log_level="warning")
