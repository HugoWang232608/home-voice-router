"""音乐管理只连接本机 Router，固定查询与操作字段，不转发外部地址或凭据。"""
import ipaddress
import json
import os

import httpx

from agent import music
from configuration import Invalid
import settings
from tools.songloft import PLAYLISTS

HOST = os.getenv("HOME_VOICE_ROUTER_BIND", "127.0.0.1")
MAX_RESPONSE = 256 * 1024
UNAVAILABLE = "暂时无法读取播放状态，请检查 Songloft 服务。"
REASONS = {
    "disabled": "请在 Router 上配置 Songloft 本地曲库路径后重启 Router。",
    "scope": "无法核对音箱权限，请检查本机设备配置。",
    "binding": "请在本机检查 Songloft 授权文件和音箱绑定。",
    "authorization": "Songloft 未确认状态，请检查插件和令牌。",
}


def _token():
    try:
        token = settings.load_settings()["token"]
    except (SystemExit, OSError, ValueError, TypeError, KeyError):
        raise Invalid("暂时无法读取 Router 内部配置。") from None
    if (type(token) is not str or len(token) < 32 or not token.isascii()
            or not token.isprintable()):
        raise Invalid("Router 内部配置格式错误。")
    return token


def _request(path, body=None):
    try:
        addr = ipaddress.IPv4Address(HOST)
    except ValueError:
        raise Invalid("请检查本机 Router 监听地址。") from None
    if not (addr.is_loopback or any(addr in ipaddress.ip_network(net) for net in
                                   ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))):
        raise Invalid("仅允许连接本机回环或私网地址。")
    headers = {"Authorization": "Bearer " + _token()}
    try:
        # 源和目的都限定在本机地址。地址变更时连接失败，不能把令牌送往其他主机。
        transport = httpx.HTTPTransport(local_address=HOST, trust_env=False)
        timeout = 13 if path == "action" else 7
        with httpx.Client(transport=transport, trust_env=False, follow_redirects=False, timeout=timeout) as client:
            with client.stream("GET" if body is None else "POST", f"http://{HOST}:8770/v1/music/" + path,
                               json=body, headers=headers) as response:
                if response.status_code in (401, 403):
                    raise Invalid("Router 内部授权无效，请检查本机配置。")
                if response.status_code != 200:
                    raise Invalid("无法读取歌单，请检查是否存在同名歌单或非本地歌曲。"
                                  if path == "library" else "Router 暂时无法读取音乐数据。")
                data = bytearray()
                for chunk in response.iter_bytes():
                    if len(data) + len(chunk) > MAX_RESPONSE:
                        raise Invalid("音乐数据超出预期大小。")
                    data.extend(chunk)
    except httpx.HTTPError:
        raise Invalid("暂时无法连接 Router，请检查本机服务。") from None
    try:
        result = json.loads(data)
        if type(result) is dict:
            return result
    except (ValueError, RecursionError):
        pass
    raise Invalid("Router 返回了无效的音乐数据。")


def _count(value):
    if type(value) is int and 0 <= value <= 10_000_000:
        return value


def _song(row, *, selection=False):
    if type(row) is dict:
        item = music.song(row.get("title"), row.get("artist"))
        if item and selection and music.valid_key(row.get("selection"), 64):
            item["selection"] = row["selection"]
        return item


def status():
    try:
        raw = _request("status")
    except Invalid as exc:
        return {"available": False, "reason": str(exc), "playlists": []}
    rows = raw.get("playlists")
    counts = {r["name"]: _count(r.get("count")) for r in rows
              if type(r) is dict and r.get("name") in PLAYLISTS} if type(rows) is list else {}
    result = {"available": False, "playlists": [{"name": n, "count": counts.get(n)} for n in PLAYLISTS]}
    if raw.get("available") is not True:
        reason = raw.get("reason")
        result["reason"] = REASONS.get(reason, UNAVAILABLE) if type(reason) is str else UNAVAILABLE
        return result
    result.update(
        available=True, state=raw.get("state") if raw.get("state") in music.STATES else "unknown",
        mode=raw.get("mode") if raw.get("mode") in music.MODES else "",
        playlist=raw.get("playlist") if raw.get("playlist") in PLAYLISTS else None,
        song=_song(raw.get("song")), volume=music.number(raw.get("volume"), 100),
        position=music.number(raw.get("position"), 7 * 86400),
        duration=music.number(raw.get("duration"), 7 * 86400),
        as_of=music.number(raw.get("as_of"), 10_000_000_000))
    if music.valid_key(raw.get("revision"), 32) and type(raw.get("actions")) is list:
        result.update(revision=raw["revision"], actions=[k for k in music.ACTIONS if k in raw["actions"]])
    return result


def search(playlist, query, page=1):
    body = {"playlist": playlist, "query": query, "page": page}
    music.search_params(body)
    raw = _request("library", body)
    total, current, items = _count(raw.get("total")), _count(raw.get("page")), raw.get("items")
    if (raw.get("name") != playlist or type(items) is not list or total is None or not current
            or current > page or len(items) > music.PAGE_SIZE):
        raise Invalid("本地歌单返回格式错误。")
    return {"name": playlist, "total": total, "page": current, "page_size": music.PAGE_SIZE,
            "items": [track for item in items if (track := _song(item, selection=True))]}


def action(body):
    music.action_params(body)
    try:
        outcome = _request("action", body).get("outcome")
    except Invalid:
        outcome = "unconfirmed"
    if outcome not in ("sent", "stale", "busy", "blocked", "unavailable", "unconfirmed"):
        outcome = "unconfirmed"
    return {"outcome": outcome}
