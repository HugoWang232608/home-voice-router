"""只查 Songloft 本地歌单元数据，播放由用户授权的 MIoT 插件负责。"""
import asyncio
from contextlib import closing
from dataclasses import dataclass
from getpass import getpass
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import tempfile
import unicodedata

import httpx

from configuration import Invalid

DB = Path(os.environ["HOME_VOICE_ROUTER_SONGLOFT_DB"]) if os.getenv("HOME_VOICE_ROUTER_SONGLOFT_DB") else None
BINDING = Path.home() / ".config/home-voice-router/songloft.json"
API = "http://127.0.0.1:58091/api/v1/jsplugin/miot"
PLAYLISTS = ("Music", "收藏")


def normalize(text):
    return re.sub(r"[\s·,，。!！《》、-]", "", unicodedata.normalize("NFKC", text)).casefold()


@dataclass(frozen=True)
class Track:
    playlist: int
    song: int
    title: str
    artist: str

    @property
    def label(self):
        title = " ".join(self.title.split())[:64]
        artist = " ".join(self.artist.split())[:36]
        return f"{artist}的《{title}》" if artist else f"《{title}》"


def _database():
    if DB is None or not DB.is_absolute():
        raise Invalid("请设置 HOME_VOICE_ROUTER_SONGLOFT_DB 指向本机曲库的绝对路径。")
    return sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True, timeout=.25)


def library(name):
    with closing(_database()) as db:
        rows = db.execute("""SELECT p.id,s.id,s.title,s.artist,s.type,s.is_video
            FROM playlists p JOIN playlist_songs ps ON ps.playlist_id=p.id
            JOIN songs s ON ps.song_id=s.id WHERE p.type='normal' AND p.name=?
            ORDER BY ps.position,ps.id""", (name,)).fetchall()
    if len({r[0] for r in rows}) > 1 or any(r[4] != "local" or r[5] for r in rows):
        raise Invalid("需要一份名称唯一、只含本地音乐的歌单。")
    return [Track(*r[:4]) for r in rows]


def choose(tracks, query):
    if not tracks:
        raise Invalid("这份歌单还是空的。")
    if not query:
        return secrets.choice(tracks)
    name = normalize(query)
    if not name:
        raise Invalid("请说出歌名或歌手。")
    exact, artist = [], []
    for track in tracks:
        title, singer = normalize(track.title), normalize(track.artist)
        if name in (title, singer + "的" + title, singer + title):
            exact.append(track)
        elif singer and name in (singer, singer + "的歌", singer + "的歌曲"):
            artist.append(track)
    if len({normalize(t.artist) for t in exact}) > 1:
        raise Invalid("有多位歌手唱过这首歌，请加上歌手名。")
    if exact:
        return exact[0]
    if artist:
        return secrets.choice(artist)
    raise Invalid("本地 Music 歌单里没有匹配到，请说完整歌名或歌手名。")


def playlist_counts():
    """轮询只取合法歌单的编号与数量，空歌单保留，缺失、重名或混合歌单不展示。"""
    with closing(_database()) as db:
        rows = db.execute("""SELECT p.name,p.id,COUNT(ps.id),
                COUNT(CASE WHEN s.type='local' AND NOT s.is_video THEN 1 END)
            FROM playlists p LEFT JOIN playlist_songs ps ON ps.playlist_id=p.id
            LEFT JOIN songs s ON s.id=ps.song_id
            WHERE p.type='normal' AND p.name IN (?,?) GROUP BY p.id,p.name""", PLAYLISTS).fetchall()
    result = {}
    for name, ident, count, valid in rows:
        result[name] = (ident, count) if name not in result and count == valid else None
    return result


def matches(tracks, query):
    """管理页允许片段搜索，语音点歌仍由 choose 严格匹配。"""
    if not query:
        return tracks
    name = normalize(query)
    if not name:
        return []
    matched = []
    for track in tracks:
        title, singer = normalize(track.title or ""), normalize(track.artist or "")
        if name in title or name in singer or name in (singer + "的" + title, singer + title):
            matched.append(track)
    return matched


def binding(entry):
    if not BINDING.exists():
        raise Invalid("尚未连接 Songloft 播放，请先在本机授权。")
    if BINDING.is_symlink() or BINDING.stat().st_mode & 0o077 or BINDING.stat().st_uid != os.getuid():
        raise Invalid("请检查 Songloft 本机授权文件权限。")
    cfg = json.loads(BINDING.read_text())
    if cfg["speaker"] != entry.ident():
        raise Invalid("小爱音箱绑定已变化，请在本机重新授权。")
    return cfg


async def api(client, endpoint, *, body=None, params=None):
    response = await client.request("GET" if body is None else "POST", API + endpoint,
                                    json=body, params=params, timeout=5)
    if response.status_code in (401, 403):
        raise Invalid("Songloft 授权无效，请在本机重新授权。")
    response.raise_for_status()
    result = response.json()
    if result.get("success") is not True:
        raise Invalid("Songloft 未确认操作，请检查音箱和歌单。")
    return result.get("data") or {}


def connection(token, transport=None):
    return httpx.AsyncClient(trust_env=False, transport=transport, follow_redirects=False,
                             headers={"Authorization": "Bearer " + token})


async def setup():
    from agent.followup import primary, plan
    from tools.discovery import catalog
    cat = catalog()
    action, = plan(cat, primary("智能音箱", cat), "play")
    library("Music")
    token = getpass("Songloft 个人令牌（输入隐藏）：").strip()
    if not token or not token.isascii() or not token.isprintable():
        raise Invalid("令牌格式错误。")
    async with connection(token) as client:
        groups = await api(client, "/mina/devices")
    candidates = [(g["account_id"], d) for g in groups for d in g["devices"]
                  if d.get("managed") and (d.get("hardware") or "").upper() == "OH2P" and d.get("deviceID")]
    if len(candidates) != 1:
        raise Invalid("需要在 Songloft 智能音箱中管理且只管理一台 OH2P。")
    account, device = candidates[0]
    name = re.sub(r"[^\w -]", "", device.get("name") or "")[:40]
    if input(f"确认将 {name}（OH2P）绑定为当前区域的智能音箱？输入 YES 继续：") != "YES":
        return
    cfg = dict(token=token, account_id=account, device_id=device["deviceID"], speaker=action.entry.ident())
    BINDING.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile("w", dir=BINDING.parent, delete=False) as f:
        json.dump(cfg, f)
    os.replace(f.name, BINDING)
    print("已保存本机授权，未播放歌曲。")


if __name__ == "__main__":
    try:
        asyncio.run(setup())
    except Invalid as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
        raise SystemExit("未能连接 Songloft 智能音箱，未更新授权。") from None
