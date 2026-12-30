"""独立的本地音乐口令，无模型工具入口，预览不接触凭据或音箱。"""
import asyncio
from dataclasses import dataclass
import re
import sqlite3
import httpx

from agent import followup, intents, timing
from agent.memory import Pending
from configuration import Invalid
from policy.validator import Request
from tools import control, songloft

CONTROLS = {
    "下一首": ("next", "下一首"), "换一首": ("next", "下一首"), "上一首": ("prev", "上一首"),
    "暂停音乐": ("pause", "暂停音乐"), "暂停播放": ("pause", "暂停音乐"),
    "继续播放": ("play", "继续播放"), "继续播放音乐": ("play", "继续播放"),
}
PLAY = re.compile(r"(?:用(?:本地|曲库|songloft))?(?:播放(?:一首|一曲)?|放一首|放首|来一首|点一首|我想听(?:一首)?)(.{1,64})", re.I)
RANDOM = {"放歌", "放点歌", "放点音乐", "随便放首歌", "随机播放", "随机播放音乐", "播放音乐", "播放本地音乐", "播放一首歌", "来一首歌", "放首歌"}
UNSAFE = re.compile(r"[?？“”「」\"'‘’]|是否|能否|可以吗|如果|别放|不要|别播|先不|取消|然后|顺便|同时|并且|提醒|定时|打开|关闭|关掉|调到|怎么|为什么|吗[。.!！]?$")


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
            control.resolve(action)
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
                    endpoint = "play"
                    target.update(playlist_id=track.playlist, song_id=track.song,
                                  play_mode="random" if kind == "random" else "order")
                else:
                    status = await songloft.api(client, "/player/status", params=target)
                    if status.get("state") not in ("playing", "paused"):
                        raise Invalid("Songloft 当前没有正在播放或暂停的歌单。")
                    if kind in ("play", "pause"):
                        if status["state"] == ("playing" if kind == "play" else "paused"):
                            return "已经在播放了。" if kind == "play" else "已经暂停了。"
                        endpoint = "toggle"
                    else:
                        endpoint = "previous" if kind == "prev" else "next"
                    if kind != "pause":
                        for name in songloft.PLAYLISTS:
                            tracks = await asyncio.to_thread(songloft.library, name)
                            if tracks and tracks[0].playlist == status.get("playlist_id"):
                                break
                        else:
                            raise Invalid("请先播放本地 Music 或收藏歌单。")
                control.resolve(action)
                writing = True
                await songloft.api(client, "/player/" + endpoint, body=target)
                timing.mark("sent")
                return "已发送" + playback.label() + "的指令。"
    except Invalid as exc:
        timing.mark("unconfirmed" if writing else "blocked", "write" if writing else "read")
        return str(exc)
    except (OSError, sqlite3.Error, httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
        timing.mark("unconfirmed" if writing else "unavailable", "write" if writing else "read")
        return "播放结果未确认，没有重试。" if writing else "暂时无法读取 Songloft，请检查本机服务和授权。"
