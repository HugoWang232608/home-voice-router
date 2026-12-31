"""本地音乐口令和管理页控制，无模型工具入口，预览不接触凭据或音箱。"""
import asyncio
from dataclasses import dataclass
import hashlib
import hmac
import re
import secrets
import sqlite3
import time

import httpx

from agent import followup, intents, timing
from agent.memory import Pending
from configuration import Invalid
from policy.validator import Request, operations
from tools import control, discovery, songloft

CONTROLS = {
    "下一首": ("next", "下一首"), "换一首": ("next", "下一首"), "上一首": ("prev", "上一首"),
    "停止播放": ("stop", "停止播放"), "停止音乐": ("stop", "停止播放"),
    "暂停音乐": ("pause", "暂停音乐"), "暂停播放": ("pause", "暂停音乐"),
    "继续播放": ("play", "继续播放"), "继续播放音乐": ("play", "继续播放"),
}
PLAY = re.compile(r"(?:用(?:本地|曲库|songloft))?(?:播放(?:一首|一曲)?|放一首|放首|来一首|点一首|我想听(?:一首)?)(.{1,64})", re.I)
RANDOM = {"放歌", "放点歌", "放点音乐", "随便放首歌", "随机播放", "随机播放音乐", "播放音乐", "播放本地音乐", "播放一首歌", "来一首歌", "放首歌"}
UNSAFE = re.compile(r"[?？“”「」\"'‘’]|是否|能否|可以吗|如果|别放|不要|别播|先不|取消|然后|顺便|同时|并且|提醒|定时|打开|关闭|关掉|调到|怎么|为什么|吗[。.!！]?$")
MODES = ("order", "loop", "random", "single", "singlePlay")
STATES = ("playing", "paused", "idle", "stopped")
PAGE_SIZE = 20
ACTIONS = {"play": "play", "pause": "pause", "previous": "prev", "next": "next",
           "track": "play", "random": "play"}
REVISION_TTL = 60
_SELECTION_KEY = secrets.token_bytes(32)


def parse(current, text):
    if songloft.DB is None:
        return None
    if text in ("本地有多少首歌", "曲库有多少首歌", "本地曲库有多少首歌"):
        return "count", ""
    if text.startswith("曲库里有没有") and len(text) > 6:
        return "find", text[6:]
    match = PLAY.fullmatch(text)
    if not match and text not in CONTROLS and text not in RANDOM:
        return None
    if UNSAFE.search(current) or intents.has_schedule(current):
        return None
    if text in CONTROLS:
        return CONTROLS[text]
    if text in RANDOM:
        return "random", ""
    if text in ("播放收藏", "播放我的收藏", "播放收藏歌单", "播放我收藏的歌"):
        return "favorite", ""
    if match and not re.search(r"音箱|音响|电台|收音机|新闻|天气预报|故事|笑话|白噪音|播客|广播|视频", match[1]):
        return "song", match[1]


def _playlist(raw, counts):
    ident = raw.get("playlist_id")
    return next((name for name in songloft.PLAYLISTS if counts.get(name) and counts[name][1]
                 and type(ident) is int and counts[name][0] == ident), None)


def _command(kind, track, raw, counts):
    """语音和网页共用的固定指令映射。调用者必须持有音箱锁。"""
    if track:
        return "play", dict(playlist_id=track.playlist, song_id=track.song,
                            play_mode="random" if kind == "random" else "order")
    if raw.get("state") not in ("playing", "paused"):
        raise Invalid("Songloft 当前没有正在播放或暂停的歌单。")
    if kind in ("play", "pause") and raw["state"] == ("playing" if kind == "play" else "paused"):
        return None, {}
    if kind != "pause" and not _playlist(raw, counts):
        raise Invalid("请先播放本地 Music 或收藏歌单。")
    return {"stop": "stop", "play": "toggle", "pause": "toggle", "prev": "previous", "next": "next"}[kind], {}


def _check_stop(entry):
    # Songloft 独立停止队列，不调用 HA 的 media_stop。部分音箱只声明播放和暂停能力。
    if not {"play", "pause"}.issubset(operations(entry)):
        raise Invalid("停止本地歌单需要音箱的播放和暂停权限。")


async def _send_once(router, client, endpoint, body):
    # 语音或网页写入后，即使插件超时，旧页面也不能再次使用操作前的状态。
    router.music_revisions = {}
    return await songloft.api(client, "/player/" + endpoint, body=body)


@dataclass(frozen=True)
class Playback:
    action: Request
    kind: str
    track: songloft.Track | None
    description: str
    account_id: str
    device_id: str

    def label(self):
        return self.description


async def handle(router, cat, command, speaker):
    kind, query = command
    timing.select("music")
    try:
        track = None
        if kind in ("count", "find", "song", "favorite", "random"):
            tracks = await asyncio.to_thread(songloft.library, "收藏" if kind == "favorite" else "Music")
            if kind == "count":
                return f"本地 Music 歌单有{len(tracks)}首歌。"
            track = songloft.choose(tracks, query)
            if kind == "find":
                return "曲库里有" + track.label + "。"
        key = followup.primary("智能音箱", cat)
        if kind == "stop":
            _check_stop(cat[key])
            # 使用独立的 stop 确认策略，不继承 play 或 pause 的免确认设置。
            action = Request(key, cat[key], "stop")
        else:
            action, = followup.plan(cat, key, "play" if track else kind)
        label = "播放" + track.label if track else query
        confirm = router.needs_confirmation([action], local=True)
        if router.preview:
            suffix = "（需确认）" if confirm else ""
            return "Songloft 音乐预览 → " + label + suffix + "，不执行播放。"
        cfg = songloft.binding(action.entry)
        playback = Playback(action, kind, track, label, cfg["account_id"], cfg["device_id"])
    except Invalid as exc:
        timing.mark("blocked", "read")
        return str(exc)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        timing.mark("unavailable", "read")
        return "暂时无法读取 Songloft，请检查本机服务和授权。"
    if confirm:
        router.pending = Pending.propose([playback], speaker)
        timing.mark("pending")
        return router.pending.prompt
    return await send(router, playback)


async def send(router, playback):
    timing.select("music")
    action, kind, track = playback.action, playback.kind, playback.track
    writing = False
    try:
        async with router.device_lock.hold([action.entry.owner]):
            entry = control.resolve(action)
            if kind == "stop":
                _check_stop(entry)
            else:
                action.service()
            cfg = songloft.binding(action.entry)
            target = {"account_id": playback.account_id, "device_id": playback.device_id}
            if any(cfg[k] != v for k, v in target.items()):
                raise Invalid("音箱绑定发生变化，请重新点歌。")
            async with songloft.connection(cfg["token"], router.transport) as client:
                if track:
                    tracks = await asyncio.to_thread(songloft.library, "收藏" if kind == "favorite" else "Music")
                    if track not in tracks:
                        raise Invalid("歌单发生变化，请重新点歌。")
                raw, counts = {}, {}
                if not track:
                    raw = await songloft.api(client, "/player/status", params=target)
                    if kind == "stop" and raw.get("state") in ("idle", "stopped"):
                        return "Songloft 当前没有正在播放或暂停的歌单。"
                    if kind != "pause":
                        counts = await asyncio.to_thread(songloft.playlist_counts)
                endpoint, fields = _command(kind, track, raw, counts)
                if not endpoint:
                    return "已经在播放了。" if kind == "play" else "已经暂停了。"
                entry = control.resolve(action)
                if kind == "stop":
                    _check_stop(entry)
                if songloft.binding(entry) != cfg:
                    raise Invalid("音箱绑定已变化，本次没有操作。")
                writing = True
                await _send_once(router, client, endpoint, {**target, **fields})
                timing.mark("sent")
                return "已发送" + playback.label() + "的指令。"
    except Invalid as exc:
        timing.mark("unconfirmed" if writing else "blocked", "write" if writing else "read")
        return str(exc)
    except (OSError, sqlite3.Error, httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
        timing.mark("unconfirmed" if writing else "unavailable", "write" if writing else "read")
        return "播放结果未确认，没有重试。" if writing else "暂时无法读取 Songloft，请检查本机服务和授权。"


def search_params(body):
    """两个 HTTP 入口共用同一套只读查询参数。"""
    if type(body) is not dict or set(body) not in ({"playlist", "query"}, {"playlist", "query", "page"}):
        raise Invalid("请求字段不匹配。")
    name, query, page = body["playlist"], body["query"], body.get("page", 1)
    if (name not in songloft.PLAYLISTS or type(query) is not str or len(query) > 80
            or not query.isprintable() or type(page) is not int or not 1 <= page <= 500_000):
        raise Invalid("请选择 Music 或收藏歌单，输入不超过 80 字的歌名或歌手，并核对页码。")
    return name, query.strip(), page


def number(value, limit):
    if type(value) in (int, float) and 0 <= value <= limit:
        return round(value)


def song(title, artist):
    if type(title) is str and title.strip():
        return {"title": title.strip()[:80], "artist": artist.strip()[:48] if type(artist) is str else ""}


def _selection(name, track):
    # 只标识本机歌单中的一首歌，浏览器拿不到插件的歌曲或歌单编号。
    return hmac.digest(_SELECTION_KEY, repr((name, track)).encode(), "sha256").hex()


def library(name, query, page):
    """只读取歌单元数据。此函数在线程中运行，不检查音箱授权或访问播放器。"""
    try:
        if not songloft.playlist_counts().get(name):
            raise Invalid("这份本地歌单不可用。")
        rows = songloft.matches(songloft.library(name), query)
        total = len(rows)
        page = min(page, max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE))
        start = (page - 1) * PAGE_SIZE
        items = []
        for track in rows[start:start + PAGE_SIZE]:
            item = song(track.title, track.artist) or song("未命名歌曲", track.artist)
            items.append({**item, "selection": _selection(name, track)})
        return {"name": name, "total": total, "page": page, "page_size": PAGE_SIZE, "items": items}
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        raise Invalid("暂时无法读取本地歌单。") from None


def _speaker(op="status"):
    cat = discovery.catalog()
    key = followup.primary("智能音箱", cat)
    action, = followup.plan(cat, key, op)
    return action


def _snapshot(entry, cfg, raw):
    # 进度和音量自然变化不会使确认过期，换歌、换设备或重新授权则会。
    current = raw.get("current_song") or {}
    values = (entry.ident(), cfg["account_id"], cfg["device_id"], cfg["token"],
              raw.get("state"), raw.get("playlist_id"), raw.get("current_index"), raw.get("play_mode"),
              current.get("id"), current.get("title"), current.get("artist"))
    return hashlib.sha256(repr(values).encode()).digest()


def _actions(entry, raw, counts):
    state = raw.get("state")
    if state not in STATES:
        return []
    allowed = operations(entry)
    actions = []
    if state in ("playing", "paused") and _playlist(raw, counts):
        actions.extend(["previous", "pause" if state == "playing" else "play", "next"])
    if any(row and row[1] for row in counts.values()):
        actions.extend(["track", "random"])
    return [k for k in actions if ACTIONS[k] in allowed]


async def status(router):
    """只查询播放状态。播放器授权与本地曲库互相独立，返回值不携带内部标识。"""
    if songloft.DB is None or not songloft.DB.is_absolute():
        return {"available": False, "reason": "disabled", "playlists": []}
    revisions = router.music_revisions
    try:
        counts = await asyncio.to_thread(songloft.playlist_counts)
    except (OSError, sqlite3.Error, ValueError, TypeError):
        counts = {}
    result = {"available": False, "playlists": [
        {"name": name, "count": counts[name][1] if counts.get(name) else None}
        for name in songloft.PLAYLISTS]}
    try:
        result["reason"] = "scope"
        entry = (await asyncio.to_thread(_speaker)).entry
        result["reason"] = "binding"
        cfg = await asyncio.to_thread(songloft.binding, entry)
        target = {k: cfg[k] for k in ("account_id", "device_id")}
        result["reason"] = "player"
        async with songloft.connection(cfg["token"], router.transport) as client:
            raw = await songloft.api(client, "/player/status", params=target)
        if type(raw) is not dict or not raw:
            return result
        current = raw.get("current_song")
        state, mode = raw.get("state"), raw.get("play_mode")
        result.update(
            available=True, reason="", state=state if state in STATES else "unknown",
            mode=mode if mode in MODES else "", volume=number(raw.get("volume"), 100),
            position=number(raw.get("position"), 7 * 86400), duration=number(raw.get("duration"), 7 * 86400),
            song=song(current.get("title"), current.get("artist")) if type(current) is dict else None,
            playlist=_playlist(raw, counts), as_of=int(time.time()), actions=[])
        actions = _actions(entry, raw, counts)
        if actions and router.music_revisions is revisions and not router.device_lock.busy([entry.owner]):
            now = time.monotonic()
            while revisions:
                first = next(iter(revisions))
                if len(revisions) < 512 and revisions[first][0] > now:
                    break
                revisions.pop(first)
            revision = secrets.token_hex(16)
            revisions[revision] = (now + REVISION_TTL, _snapshot(entry, cfg, raw), actions, counts)
            result.update(revision=revision, actions=actions)
    except Invalid:
        if result["reason"] == "player":
            result["reason"] = "authorization"
    except (OSError, httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        pass
    return result


def valid_key(value, length):
    return type(value) is str and len(value) == length and re.fullmatch("[0-9a-f]+", value) is not None


def action_params(body):
    if type(body) is not dict or type(body.get("action")) is not str or body["action"] not in ACTIONS:
        raise Invalid("不支持这个音乐操作。")
    fields = {"action", "revision"}
    if body["action"] in ("track", "random"):
        fields.add("playlist")
        if body.get("playlist") not in songloft.PLAYLISTS:
            raise Invalid("请选择 Music 或收藏歌单。")
    if body["action"] == "track":
        fields.add("selection")
        if not valid_key(body.get("selection"), 64):
            raise Invalid("请重新选择本地歌单中的歌曲。")
    if set(body) != fields or not valid_key(body.get("revision"), 32):
        raise Invalid("请刷新音乐页后重新确认。")
    return body


def _selected(body, counts):
    name = body["playlist"]
    if not counts.get(name) or not counts[name][1]:
        return None
    tracks = songloft.library(name)
    if len(tracks) != counts[name][1] or any(t.playlist != counts[name][0] for t in tracks):
        return None
    if body["action"] == "random":
        return songloft.choose(tracks, "")
    return next((t for t in tracks if _selection(name, t) == body["selection"]), None)


async def perform(router, body):
    """每个状态凭据只使用一次。两端同时操作时不排队，写入前在设备锁内重新核对。"""
    revisions = router.music_revisions
    saved = revisions.pop(body["revision"], None)
    if not saved or saved[0] <= time.monotonic():
        return "stale"
    kind = body["action"]
    if kind not in saved[2]:
        return "blocked"
    writing = False
    try:
        async with asyncio.timeout(11):
            action = await asyncio.to_thread(_speaker, ACTIONS[kind])
            entry = action.entry
            if router.device_lock.busy([entry.owner]):
                return "busy"
            async with router.device_lock.hold([entry.owner]):
                if router.music_revisions is not revisions:
                    return "stale"
                cfg = await asyncio.to_thread(songloft.binding, entry)
                target = {k: cfg[k] for k in ("account_id", "device_id")}
                async with songloft.connection(cfg["token"], router.transport) as client:
                    raw = await songloft.api(client, "/player/status", params=target)
                    if not isinstance(raw, dict) or not raw:
                        return "unavailable"
                    if _snapshot(entry, cfg, raw) != saved[1]:
                        return "stale"
                    counts = await asyncio.to_thread(songloft.playlist_counts)
                    if kind not in _actions(entry, raw, counts):
                        return "blocked"
                    track = None
                    if kind in ("track", "random"):
                        # 随机播放没有单曲标识，须核对原歌单编号与数量。
                        if kind == "random" and counts.get(body["playlist"]) != saved[3].get(body["playlist"]):
                            return "stale"
                        track = await asyncio.to_thread(_selected, body, counts)
                        if not track:
                            return "stale"
                    endpoint, fields = _command(kind if track else action.op, track, raw, counts)
                    if not endpoint or saved[0] <= time.monotonic():
                        return "stale"
                    control.resolve(action)
                    action.service()
                    if songloft.binding(entry) != cfg:
                        return "stale"
                    writing = True
                    reply = await _send_once(router, client, endpoint, {**target, **fields})
                    if endpoint == "toggle" and reply.get("state") not in (
                            None, "playing" if kind == "play" else "paused"):
                        return "unconfirmed"
                    return "sent"
    except Invalid:
        return "unconfirmed" if writing else "blocked"
    except (OSError, httpx.HTTPError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return "unconfirmed" if writing else "unavailable"
