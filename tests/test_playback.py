"""Offline speaker protocol, history compatibility, timing and isolation."""
import asyncio
import contextlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from agent import timing
from configuration import IDS
from main import make_app
from tests import test_history_flow as flow
from tests.fixtures import Fixtures
from tools.mcp import MCP
from voice_history import History, valid_report

FIRST = "a" * 32
SECOND = "b" * 32
PEER = "192.0.2.1"
HEADER = "X-XiaoAI-Turn"
REPORT = "/v1/playback"


def event(key=FIRST, **updates):
    return {**dict(turn_id=key, state="returned", code=0, elapsed_ms=5400,
                   tts_ms=4100, prepare_ms=420, play_ms=3600), **updates}


def started(key=FIRST):
    return event(key, state="started", code=None, elapsed_ms=1300, tts_ms=0,
                 prepare_ms=None, play_ms=None)


class PlaybackStore(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()))/"private/history.sqlite3"
        self.store = History(self.path)
        self.store.toggle(True)

    def hear(self, key=FIRST, peer=PEER):
        self.store.heard(peer, "你好。", "你好。", "local", 104, turn_id=key)

    def pending(self, key=FIRST, peer=PEER):
        self.hear(key, peer)
        idx = self.store.begin(peer, "你好。", turn_id=key)
        self.assertIsInstance(idx, int)
        self.store.finish(idx, "你好。", "chat", "ok", 208, "done", durations={"llm_ms": 190})
        return idx

    def rows(self):
        return self.store.snapshot()["records"]

    def test_old_schema_is_upgraded_without_touching_previous_answers(self):
        self.pending(None)
        with contextlib.closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE turn_metrics")
        old, = self.rows()
        self.assertEqual((old["playback"], old["timings"], old["router_ms"]), ("none", {}, 208))
        self.pending()
        self.store.playback(PEER, event())
        new, same_old = self.rows()
        self.assertEqual(old, same_old)
        self.assertEqual(new["playback"], "returned")
        self.assertEqual(new["timings"]["before_play_ms"], 1720)
        self.assertEqual(new["timings"]["total_ms"], 5400)
        self.assertEqual(new["timings"]["tts_ms"], 4100)

    def test_same_words_legacy_overlap_reordered_reports_and_duplicate_ids(self):
        self.hear(FIRST)
        self.hear(SECOND)
        self.hear(None)
        self.hear(FIRST)
        self.assertEqual(len(self.rows()), 3)
        for key in (FIRST, None, SECOND):
            turn = self.store.begin(PEER, "你好", turn_id=key)
            self.store.finish(turn, "答复", "chat", "ok", 10, "done")
        self.store.playback(PEER, event(SECOND))
        self.store.playback(PEER, started(SECOND))
        self.store.playback(PEER, event(SECOND, state="player", code=7))
        self.store.playback(PEER, started())
        self.assertEqual([r["playback"] for r in self.rows()], ["none", "returned", "started"])
        self.store.playback(PEER, event(state="synthesis", code=13, play_ms=None))
        self.assertEqual(self.rows()[2]["playback"], "synthesis")
        self.assertNotIn("before_play_ms", self.rows()[2]["timings"])
        self.assertIsNone(self.store.begin(PEER, "你好", turn_id=FIRST))

    def test_peer_id_and_text_are_all_required_and_private(self):
        other = "192.0.2.4"
        self.hear()
        for peer, text, key in ((other, "你好", FIRST), (PEER, "别的问题", FIRST),
                                (PEER, "你好", SECOND), (PEER, "你好", "bad")):
            self.assertIsNone(self.store.begin(peer, text, turn_id=key))
        self.store.playback(PEER, event())
        self.assertEqual(self.rows()[0]["state"], "heard")
        self.pending(FIRST, other)
        self.store.playback(PEER, event())
        self.assertEqual(self.rows()[0]["playback"], "pending")
        self.store.playback(other, event())
        self.assertEqual(self.rows()[0]["playback"], "returned")
        for private in (PEER, other, FIRST, "speaker_key", "turn_id", "reported", "link"):
            self.assertNotIn(private, json.dumps(self.rows()))
        for private in (PEER, other, FIRST):
            self.assertNotIn(private.encode(), self.path.read_bytes())

    def test_missing_when_overdue_and_late_result_within_window(self):
        now = time.time()
        self.pending()
        with patch("voice_history.time.time", return_value=now + 21):
            self.assertEqual(self.rows()[0]["playback"], "missing")
            self.store.playback(PEER, started())
            self.assertEqual(self.rows()[0]["playback"], "started")
        with patch("voice_history.time.time", return_value=now + 202):
            self.assertEqual(self.rows()[0]["playback"], "missing")
            self.store.playback(PEER, event())
            self.assertEqual(self.rows()[0]["playback"], "returned")
        self.pending(SECOND)
        with patch("voice_history.time.time", return_value=now + 601):
            self.store.playback(PEER, event(SECOND))
            self.assertEqual(self.rows()[0]["playback"], "missing")

    def test_pause_delete_clear_and_late_events(self):
        idx = self.pending()
        self.store.toggle(False)
        self.store.playback(PEER, event())
        self.store.toggle(True)
        self.store.playback(PEER, event())
        self.assertEqual(self.rows()[0]["playback"], "missing")
        self.store.remove(idx)
        self.store.playback(PEER, event())
        self.assertEqual(self.rows(), [])
        self.pending(SECOND)
        self.store.clear()
        self.store.playback(PEER, event(SECOND))
        self.assertIsNone(self.store.begin(PEER, "你好。", turn_id=SECOND))
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM turn_metrics").fetchone()[0], 0)
        self.assertEqual(self.rows(), [])

    def test_invalid_reports(self):
        for item in (None, [], {}, {**event(), "answer":"unexpected"}, event(code=False), event(turn_id="X"*32),
                     event(state={}), event(elapsed_ms=-1), event(elapsed_ms=600001), event(play_ms=4010),
                     event(prepare_ms=1.5), event(tts_ms=0), event(tts_ms=None), event(code=12),
                     event(state="player"), event(state="started"), event(state="spoken"), event(code=257)):
            self.assertFalse(valid_report(item), item)
        for status in ("synthesis", "audio", "player", "interrupted", "failed"):
            self.assertTrue(valid_report(event(state=status,code=1,prepare_ms=None,play_ms=None)))


class PlaybackFlow(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = flow.HistoryFlow.asyncSetUp
    client = flow.HistoryFlow.client
    ask = flow.HistoryFlow.ask
    hear = flow.HistoryFlow.hear
    rows = flow.HistoryFlow.rows
    assert_private = flow.HistoryFlow.assert_private

    async def tracked(self, text="你好。"):
        self.local.return_value = text
        self.speech.headers[HEADER] = self.chat.headers[HEADER] = FIRST
        return flow.user(await self.hear())

    async def test_local_clock_tracks_one_turn_without_model_or_native_callback(self):
        user = await self.tracked("现在几点？")
        tools = [{"type": "function", "function": {"name": "get_current_time", "parameters": {}}}]
        with patch.object(self.app.state.router, "llm", side_effect=AssertionError("model prohibited")):
            reply = await self.ask([user], tools)
        self.assertNotIn("tool_calls", reply)
        pending, = self.rows()
        self.assertEqual((pending["route"], pending["state"], pending["playback"]), ("local_time", "done", "pending"))
        self.assertEqual(pending["answer"], reply["content"])
        self.assertIn("route=local_time tools=0 entities=0 model_calls=0", self.stdout.getvalue())
        self.assertEqual((await self.chat.post(REPORT, json=event())).status_code, 204)
        final, = self.rows()
        self.assertEqual((final["id"], final["playback"]), (pending["id"], "returned"))
        self.assertEqual(final["timings"]["before_play_ms"], 1720)
        for field in ("llm_ms", "native_ms", "ha_ms", "web_ms"):
            self.assertNotIn(field, final["timings"])

    async def test_from_asr_to_real_http_handlers_with_native_tool(self):
        user = await self.tracked("纽约现在几点？")
        tools = [{"type": "function", "function": {"name": "get_current_time","parameters": {}}}]
        self.reply = {"tool_calls": [{"type":"function", "id":"time-id",
                                      "function":{"name":"get_current_time", "arguments":"{}"}}]}
        assistant = await self.ask([user], tools)
        initial, = self.rows()
        self.assertEqual((initial["state"], initial["playback"]), ("native", "none"))
        await self.chat.post(REPORT,json=event())
        self.assertEqual(self.rows()[0]["playback"], "none")
        await asyncio.sleep(0.01)
        self.reply = {"content": "现在八点。"}
        await self.ask([user,assistant,{"role":"tool","tool_call_id":"time-id","content":"8:00"}], tools)
        row, = self.rows()
        self.assertEqual((row["playback"], row["answer"]), ("pending","现在八点。"))
        self.assertIn("llm_ms", row["timings"])
        self.assertGreaterEqual(row["timings"]["native_ms"], 8)
        self.assertGreaterEqual(row["router_ms"], initial["router_ms"])
        other = await self.client(self.app, "192.0.2.88")
        self.assertEqual((await other.post(REPORT,json=event())).status_code,204)
        self.assertEqual(self.rows()[0]["playback"], "pending")
        for body in (started(),event()):
            response = await self.chat.post(REPORT,json=body)
            self.assertEqual((response.status_code,response.content),(204,b""))
            self.assertEqual(self.rows()[0]["playback"],body["state"])
        self.assert_private(FIRST, "time-id")

    async def test_report_authentication_size_and_no_device_or_chat(self):
        with patch.object(self.app.state.router, "turn", side_effect=AssertionError("chat must never run")):
            for headers, body, expected in (({"Authorization": "Bearer bad"},event(),401),
                     ({"Origin":"http://wrong"},event(),401),({"Content-Type":"text/plain"},event(),415),
                     ({},event(content="malformed"),400),({},{"xx":"a"*1500},413),({},event(),204)):
                res = await self.chat.post(REPORT,json=body,headers=headers)
                self.assertEqual(res.status_code,expected)
            res = await self.chat.post(REPORT,content=b"{bad",headers={"Content-Type":"application/json"})
            self.assertEqual(res.status_code,400)
            self.assertEqual(self.rows(),[])
            self.assertNotIn(FIRST,self.stdout.getvalue())

    async def test_history_outage_does_not_affect_voice(self):
        self.path.unlink()
        self.path.mkdir()
        answer = await self.ask([await self.tracked()])
        self.assertEqual(answer["content"], "欢迎回来。")
        self.assertEqual((await self.chat.post(REPORT,json=event())).status_code,204)

    async def test_interrupted_does_not_override_device_state_or_neighbor(self):
        await self.ask([await self.tracked()])
        await self.chat.post(REPORT,json=event(state="interrupted",code=None,prepare_ms=None,play_ms=None))
        self.speech.headers[HEADER] = self.chat.headers[HEADER] = SECOND
        await self.ask([flow.user(await self.hear())])
        await self.chat.post(REPORT,json=event())
        b, a = self.rows()
        self.assertEqual((a["outcome"], a["playback"], b["playback"]), ("ok","interrupted","pending"))


class ControlTiming(Fixtures, unittest.IsolatedAsyncioTestCase):
    async def test_history_and_log_use_milliseconds_once(self):
        clock = self.enterContext(patch.object(timing, "time", wraps=time))
        clock.perf_counter.return_value = 0.0
        log = io.StringIO()

        async def advance(ms):
            clock.perf_counter.return_value += ms / 1000

        @timing.measure("ha")
        async def control():
            with timing.device_step("write"):
                await advance(125)
            with timing.device_step("verify"):
                await advance(320)

        with contextlib.redirect_stdout(log), timing.trace():
            stats = timing.active.get()
            for stage, ms in (("llm", 648), ("search", 150), ("fetch", 82), ("llm", 483)):
                await timing.measure(stage)(advance)(ms)
            await control()
        self.assertEqual(stats.durations(), {
            "llm_ms": 1131, "web_ms": 232, "ha_ms": 445, "write_ms": 125, "verify_ms": 320,
        })
        for key in ("llm_ms", "web_ms", "ha_ms"):
            self.assertIn(f"{key}={stats.durations()[key]}", log.getvalue().split())

    async def test_device_and_search_stage_measurements(self):
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        history = History(folder/"history.sqlite3")
        history.toggle(True)
        def upstream(req):
            self.assertNotIn(HEADER,req.headers)
            self.assertNotIn(FIRST.encode(),req.content)
            if req.url.path.endswith("/tools/search"):
                return httpx.Response(200,json={"results":[{"title":"演示资料"}]})
            return httpx.Response(200,json={"choices":[{"message":{"content":"演示回复"}}]})
        app=make_app(dict(path="/fake",token="test",deepseek_key="mock"),httpx.MockTransport(upstream),history=history)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app,client=(PEER,10000)),
                                     headers={"Authorization":"Bearer test"},base_url="http://local") as client:
            text="关灯"
            history.heard(PEER,text,text,"local",33,turn_id=FIRST)
            with patch.object(MCP,"write",new_callable=AsyncMock) as write, patch.object(
                    MCP,"call",new_callable=AsyncMock,return_value={"entity_id":IDS["lamp"],"state":"off"}):
                await client.post("/v1/chat/completions",json={"messages":[flow.user(text)]},headers={HEADER:FIRST})
                await client.post(REPORT,json=event(state="player",code=7))
                write.assert_awaited_once()
            row,=history.snapshot()["records"]
            self.assertEqual((row["outcome"],row["playback"],row["playback_code"]),("verified","player",7))
            self.assertTrue({"write_ms","verify_ms","ha_ms"} <= row["timings"].keys())
            await client.post("/v1/chat/completions",json={"messages":[flow.user("今天有什么科技新闻")]})
            news=history.snapshot()["records"][0]
            self.assertTrue({"web_ms","llm_ms"} <= news["timings"].keys())
            self.assertEqual(news["playback"],"none")
