import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from agent import music, intents, timing
from agent.preview import explain
from agent.router import Router
from configuration import DIALOGUE, Invalid, PERMISSIONS
from tests.fixtures import Fixtures
from tools import songloft


class MusicTests(Fixtures, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(songloft, "DB", tmp / "db"))
        self.enterContext(patch.object(songloft, "BINDING", tmp / "cfg"))
        self.db = sqlite3.connect(songloft.DB)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE playlists(id,name,type);
            CREATE TABLE playlist_songs(id,playlist_id,song_id,position);
            CREATE TABLE songs(id,title,artist,type,is_video);
            INSERT INTO playlists VALUES(4,'Music','normal'),(1,'收藏','normal');
            INSERT INTO songs VALUES(10,'春风','歌手甲','local',0),(11,'春风','歌手乙','local',0),
                (12,'星空','歌手乙','local',0),(13,'未知','歌手丙','remote',0);
            INSERT INTO playlist_songs VALUES(1,4,10,1),(2,4,11,2),(3,4,12,3);
        """)
        self.calls = []
        self.state = "playing"
        self.timeout = False

        def transport(request):
            self.assertEqual(request.url.host, "127.0.0.1")
            self.assertEqual(request.url.port, 58091)
            self.assertEqual(request.headers["Authorization"], "Bearer fake")
            self.calls.append(request)
            if self.timeout:
                raise httpx.ReadTimeout("demo")
            return httpx.Response(200, json={"success": True, "data": {"state": self.state, "playlist_id": 4}})
        self.router = Router({"path": "/test"}, httpx.MockTransport(transport))

    async def ask(self, text):
        result = await self.router.turn({"messages": [{"role": "user", "content": text}]})
        return result["choices"][0]["message"]["content"]

    def authorize(self):
        return self.enterContext(patch.object(songloft, "binding", return_value={
            "token": "fake", "account_id": "A", "device_id": "D"}))

    async def test_preview_only(self):
        auth = self.authorize()
        for text in ("播放一首星空", "点一首星空", "放首星空", "播放歌手甲的春风", "我想听歌手乙的歌",
                     "下一首", "上一首", "放点音乐", "暂停音乐", "继续播放"):
            self.assertIn("音乐预览", await explain(text), text)
        for text in ("停止播放。", "小爱同学，请停止音乐。"):
            self.assertIn("音乐预览 → 停止播放（需确认）", await explain(text), text)
        auth.assert_not_called()
        self.assertFalse(self.calls)

    async def test_lookup(self):
        self.assertIn("3首", await self.ask("本地曲库有多少首歌"))
        self.assertIn("歌手乙", await self.ask("曲库里有没有星空"))
        self.assertIn("多位歌手", await self.ask("播放春风"))
        self.assertIn("没有匹配", await self.ask("播放未知"))
        self.assertIn("空的", await self.ask("播放收藏"))
        self.assertIn("授权", await self.ask("播放星空"))
        self.assertFalse(self.calls)

    async def test_no_command(self):
        for text in ("别播放星空", "播放星空吗？", "明天播放星空", "播放星空然后关灯", "播放天气预报",
                     "播放电台", "我喜欢听歌", "请问下一首是什么", "五分钟后播放音乐",
                     "停止对话", "不要停止播放", "停止播放？", "五分钟后停止音乐", "停止音乐然后关灯",
                     "停止播放电视", "“停止播放”是什么意思"):
            self.assertIsNone(music.parse(text, intents.normalize(text)), text)
        self.authorize()
        self.assertIn("只管理", await self.ask("客厅播放音乐"))
        with patch.dict(PERMISSIONS, {"read_only_devices": ["智能音箱"]}):
            await self.ask("播放星空")
        self.assertFalse(self.calls)

    @patch.dict(DIALOGUE, confirm_writes=False)
    async def test_send_once(self):
        self.authorize()
        self.assertIn("已发送", await self.ask("播放歌手甲的春风"))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(json.loads(self.calls[0].content), {"song_id": 10, "playlist_id": 4, "play_mode":"order",
                                                            "account_id":"A", "device_id":"D"})
        self.timeout = True
        with timing.trace():
            info = timing.active.get()
            self.assertIn("未确认", await self.ask("播放星空"))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual((info.route, info.outcome), ("music", "unconfirmed"))

    @patch.dict(DIALOGUE, confirm_writes=False)
    async def test_control(self):
        self.authorize()
        await self.ask("下一首")
        self.assertEqual([r.url.path.rsplit("/", 1)[1] for r in self.calls], ["status", "next"])
        self.assertIn("已经在播放", await self.ask("继续播放"))
        self.assertEqual(len(self.calls), 3)
        await self.ask("暂停音乐")
        self.assertTrue(self.calls[-1].url.path.endswith("/toggle"))
        self.state = "paused"
        await self.ask("暂停音乐")
        self.assertEqual(self.calls[-1].method, "GET")
        await self.ask("继续播放")
        self.assertTrue(self.calls[-1].url.path.endswith("/toggle"))

    async def test_stop_has_its_own_confirmation_and_never_toggles(self):
        self.authorize()
        with patch.dict(PERMISSIONS["immediate"], {"智能音箱": ["play", "pause"]}):
            for state, phrase in (("playing", "停止播放。"), ("paused", "停止音乐")):
                self.state = state
                self.calls.clear()
                prompt = await self.ask(phrase)
                self.assertIn("停止播放", prompt)
                self.assertIn(DIALOGUE["confirm"], prompt)
                self.assertFalse(self.calls)
                self.assertIn("已发送停止播放", await self.ask(DIALOGUE["confirm"]))
                await self.ask(DIALOGUE["confirm"])
                self.assertEqual([(r.method, r.url.path.rsplit("/", 1)[1]) for r in self.calls],
                                 [("GET", "status"), ("POST", "stop")])
                self.assertEqual(json.loads(self.calls[-1].content), {"account_id": "A", "device_id": "D"})

    async def test_stop_revalidates_permission_and_binding(self):
        auth = self.authorize()
        await self.ask("停止播放")
        with patch.dict(PERMISSIONS, read_only_devices=["智能音箱"]):
            self.assertIn("权限", await self.ask(DIALOGUE["confirm"]))
        self.assertFalse(self.calls)
        await self.ask("停止音乐")
        auth.side_effect = [auth.return_value, {**auth.return_value, "device_id": "changed"}]
        self.assertIn("绑定", await self.ask(DIALOGUE["confirm"]))
        self.assertEqual([r.method for r in self.calls], ["GET"])

    @patch.dict(DIALOGUE, confirm_writes=False)
    async def test_stop_only_active_local_queue(self):
        self.authorize()
        for state in ("stopped", "idle"):
            self.state = state
            self.assertIn("没有正在播放", await self.ask("停止播放"))
        self.state = "playing"
        with patch.object(songloft, "playlist_counts", return_value={"Music": (99, 5)}):
            self.assertIn("本地", await self.ask("停止音乐"))
        self.assertEqual([r.method for r in self.calls], ["GET"] * 3)

    async def test_mixed_playlist(self):
        self.authorize()
        self.db.execute("INSERT INTO playlist_songs VALUES(4,4,13,4)")
        self.db.commit()
        self.assertIn("本地音乐", await self.ask("播放星空"))
        self.assertFalse(self.calls)

    def test_wrong_binding(self):
        songloft.BINDING.write_text('{"speaker":"wrong"}')
        songloft.BINDING.chmod(0o600)
        with self.assertRaises(Invalid):
            songloft.binding(type("Speaker", (), {"ident": lambda _: "other"})())

    def test_disabled_without_library_path(self):
        with patch.object(songloft, "DB", None):
            for text in ("放点音乐", "下一首", "曲库有多少首歌", "停止播放", "停止音乐"):
                self.assertIsNone(music.parse(text, text))

    async def test_default_confirmation_sends_selected_track_once(self):
        self.authorize()
        prompt = await self.ask("播放星空")
        self.assertIn("星空", prompt)
        self.assertIn(DIALOGUE["confirm"], prompt)
        self.assertFalse(self.calls)
        self.assertIn("已发送", await self.ask(DIALOGUE["confirm"]))
        await self.ask(DIALOGUE["confirm"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(json.loads(self.calls[0].content)["song_id"], 12)

    async def test_confirmation_rechecks_target_and_scope(self):
        auth = self.authorize()
        await self.ask("下一首")
        auth.return_value["device_id"] = "changed"
        self.assertIn("绑定发生变化", await self.ask(DIALOGUE["confirm"]))
        await self.ask("播放星空")
        with patch.dict(PERMISSIONS, read_only_devices=["智能音箱"]):
            await self.ask(DIALOGUE["confirm"])
        self.assertFalse(self.calls)

    async def test_confirmation_rechecks_library(self):
        self.authorize()
        await self.ask("播放星空")
        self.db.execute("DELETE FROM playlist_songs WHERE song_id=12")
        self.db.commit()
        self.assertIn("歌单发生变化", await self.ask(DIALOGUE["confirm"]))
        self.assertFalse(self.calls)

    async def test_speaker_needs_matching_history(self):
        self.authorize()
        await self.router.turn({"messages": [{"role": "user", "content": "下一首"}],
                                "tools": [{"type": "function", "function": {"name": "end_conversation"}}]})
        await self.ask(DIALOGUE["confirm"])
        self.assertFalse(self.calls)

    async def test_setup_saves_private_binding_without_playing(self):
        from tools.discovery import catalog
        from agent.followup import primary
        cat = catalog()
        entry = cat[primary("智能音箱", cat)]
        devices = [{"account_id": "A", "devices": [{"deviceID": "D", "managed": True,
                                                     "hardware": "OH2P", "name": "示例"}]}]
        with patch.object(songloft, "getpass", return_value="mock"), patch("builtins.input", return_value="YES"), \
                patch.object(songloft, "api", return_value=devices) as api:
            await songloft.setup()
            api.assert_awaited_once()
            self.assertEqual(api.await_args.args[1], "/mina/devices")
        self.assertEqual(songloft.BINDING.stat().st_mode & 0o777, 0o600)
        self.assertEqual(songloft.binding(entry)["device_id"], "D")
