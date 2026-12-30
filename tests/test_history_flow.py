"""Synthetic ASR → Router requests with separate connections to a temporary history."""
import asyncio
from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch
import wave

import httpx

from configuration import DIALOGUE
from main import make_app
from voice_history import History


def load_asr():
    path = Path(__file__).resolve().parents[1] / "asr" / "server.py"
    spec = importlib.util.spec_from_file_location("asr_for_history_tests", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def silence():
    data = io.BytesIO()
    with wave.open(data, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(bytes(6400))
    return data.getvalue()


def user(text):
    return {"role": "user", "content": text}


class HistoryFlow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stdout = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch("tools.discovery.catalog", return_value={}))
        self.enterContext(patch("httpx.AsyncHTTPTransport.handle_async_request",
                                side_effect=AssertionError("network prohibited")))
        self.enterContext(patch("httpx.HTTPTransport.handle_request",
                                side_effect=AssertionError("network prohibited")))
        self.path = Path(self.enterContext(TemporaryDirectory())) / "history.sqlite3"
        self.history = History(self.path)
        self.history.toggle(True)
        self.asr = load_asr()
        self.local = Mock(return_value="你好。")
        self.remote = Mock(return_value="早上好！")
        cfg = dict(provider="local", local={"model": "fake"}, fallback=True,
                   fallback_provider="deepseek", slow_fallback=True)
        engine = self.asr.Router(cfg, local_factory=lambda _: self.local,
                                 deepseek_factory=lambda: self.remote)
        asr = self.asr.create_app(engine, "synthetic-auth", history=History(self.path))
        await self.enterAsyncContext(asr.router.lifespan_context(asr))
        self.speech = await self.client(asr)
        self.reply = {"content": "**欢迎回来**。", "reasoning_content": "hidden-reasoning"}

        async def upstream(request):
            self.assertEqual(request.url.path, "/chat/completions")
            return httpx.Response(200, json={"choices": [{"message": self.reply}]})

        self.app = make_app(dict(path="/fake", token="synthetic-auth", deepseek_key="fake-key"),
                            httpx.MockTransport(upstream), history=History(self.path))
        self.chat = await self.client(self.app)

    async def client(self, app, host="192.0.2.1"):
        transport = httpx.ASGITransport(app=app, client=(host, 12345))
        return await self.enterAsyncContext(httpx.AsyncClient(
            transport=transport, base_url="http://test", trust_env=False,
            headers={"Authorization": "Bearer " + "synthetic-auth"}))

    def rows(self):
        return self.history.snapshot()["records"]

    async def hear(self):
        result = await self.speech.post("/v1/audio/transcriptions",
                                        files={"file": ("fake-name.wav", silence(), "audio/wav")})
        self.assertEqual(result.status_code, 200)
        return result.json()["text"]

    async def ask(self, messages, tools=(), client=None):
        result = await (client or self.chat).post("/v1/chat/completions",
                                                  json={"messages": messages, "tools": tools})
        self.assertEqual(result.status_code, 200)
        return result.json()["choices"][0]["message"]

    def assert_private(self, *secrets):
        snapshot = json.dumps(self.history.snapshot(), ensure_ascii=False)
        content = self.path.read_bytes()
        for value in ("fake-name.wav", "synthetic-auth", "fake-key", "hidden-reasoning", *secrets):
            self.assertNotIn(value, snapshot)
            self.assertNotIn(value.encode(), content)
            self.assertNotIn(value, self.stdout.getvalue())

    async def test_one_row_contains_only_current_prompt_and_final_speech(self):
        text = await self.hear()
        before, = self.rows()
        self.assertEqual((before["text"], before["provider"], before["state"]), (text, "local", "heard"))
        prompt = "最近对话历史：\n用户：旧的问题\n助手：旧的回答\n当前用户：" + text
        answer = await self.ask([{"role": "system", "content": "private-instruction"},
                                 user([{"type": "text", "text": prompt}])])
        after, = self.rows()
        self.assertEqual((after["id"], after["state"], after["route"]), (before["id"], "done", "chat"))
        self.assertEqual((after["text"], after["answer"]), (text, answer["content"]))
        self.assertEqual(after["answer"], "欢迎回来。")
        for key in ("asr_ms", "router_ms"):
            self.assertGreaterEqual(after[key], 0)
        self.assert_private("旧的问题", "旧的回答", "private-instruction", "**欢迎回来**")
        self.assertNotIn(text, self.stdout.getvalue())
        self.assertNotIn(answer["content"], self.stdout.getvalue())

    async def test_filtered_interjections_and_silence_have_no_reply(self):
        self.local.side_effect = ["嗯。", ""]
        for raw in ("嗯。", ""):
            self.assertEqual(await self.hear(), "")
            row = self.rows()[0]
            self.assertEqual((row["text"], row["state"]), (raw, "empty"))
            self.assertFalse(row["answer"])
        self.assertEqual(len(self.rows()), 2)
        self.remote.assert_not_called()

    async def test_unrelated_router_request_and_different_speaker_cannot_steal_row(self):
        text = await self.hear()
        other = await self.client(self.app, "192.0.2.2")
        await self.ask([user(text)], client=other)
        await self.ask([user("早上好")])
        self.reply = {"content": "本机回复。"}
        await self.ask([user(text)])
        different, other_speaker, original = self.rows()
        self.assertEqual((original["text"], original["answer"]), (text, "本机回复。"))
        for row in (different, other_speaker):
            self.assertIsNone(row["provider"])
            self.assertEqual(row["answer"], "欢迎回来。")

    async def test_identical_consecutive_questions_are_distinct_turns(self):
        for answer in ("第一轮", "第二轮"):
            self.reply = {"content": answer}
            await self.ask([user(await self.hear())])
        self.assertEqual([(r["provider"], r["answer"]) for r in self.rows()],
                         [("local", "第二轮"), ("local", "第一轮")])

    async def test_out_of_order_web_and_chat_replies_stay_with_their_transcript(self):
        self.local.side_effect = ["今天有什么新闻", "你好"]
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(*_):
            entered.set()
            await release.wait()
            return {"content": "较晚完成的简报。"}

        with patch.dict(DIALOGUE, web_search=True), patch.object(self.app.state.router, "web_reply",
                                                                side_effect=delayed):
            first = asyncio.create_task(self.ask([user(await self.hear())]))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                await self.ask([user(await self.hear())])
                newer, older = self.rows()
                self.assertEqual((newer["state"], older["state"]), ("done", "thinking"))
            finally:
                release.set()
                await first
        self.assertEqual([(r["text"], r["answer"]) for r in self.rows()],
                         [("你好", "欢迎回来。"), ("今天有什么新闻", "较晚完成的简报。")])

    async def test_native_result_updates_original_turn_without_saving_tool_data(self):
        self.local.return_value = "纽约现在几点了？"
        asked = user(await self.hear())
        tools = [{"type": "function", "function": {"name": "get_current_time", "parameters": {}}}]
        self.reply = {"tool_calls": [{"type": "function", "id": "clock-id",
                                      "function": {"name": "get_current_time",
                                                   "arguments": '{"note":"private-arguments"}'}}]}
        call = await self.ask([asked], tools)
        pending, = self.rows()
        self.assertEqual(pending["state"], "native")
        self.assertFalse(pending["answer"])
        await self.ask([user("取消")])
        self.reply = {"content": "现在是下午三点。"}
        tool = {"role": "tool", "tool_call_id": call["tool_calls"][0]["id"], "content": "private-tool-result"}
        response = await self.ask([asked, call, tool], tools)
        rows = {row["id"]: row for row in self.rows()}
        self.assertEqual(len(rows), 2)
        row = rows[pending["id"]]
        self.assertEqual((row["state"], row["answer"]), ("done", response["content"]))
        self.assertEqual(row["answer"], "现在是下午三点。")
        self.assert_private("private-arguments", "private-tool-result")

    async def test_spoken_goodbye_uses_native_exit_before_final_answer(self):
        tools = [{"type": "function", "function": {"name": "end_conversation", "parameters": {}}}]
        for phrase in ("没事啦。", "好的，没事啦。"):
            self.local.return_value = phrase
            asked = user("最近对话历史：\n用户：明天天气怎么样？\n助手：多云。\n当前用户：" + await self.hear())
            call = await self.ask([asked], tools)
            function = call["tool_calls"][0]
            self.assertEqual(function["function"]["name"], "end_conversation")
            self.assertEqual(json.loads(function["function"]["arguments"]), {"reason": "explicit_stop"})
            pending = self.rows()[0]
            self.assertEqual((pending["text"], pending["state"], pending["answer"]), (phrase, "ended", ""))
            result = {"role": "tool", "tool_call_id": function["id"],
                      "content": '{"should_end":true,"reason":"explicit_stop"}'}
            answer = await self.ask([asked, call, result], tools)
            row = self.rows()[0]
            self.assertEqual((row["id"], row["state"], row["route"]), (pending["id"], "done", "native_result"))
            self.assertEqual(row["answer"], DIALOGUE["goodbye"])
            self.assertEqual(answer["content"], DIALOGUE["goodbye"])
        self.assertEqual(len(self.rows()), 2)
        self.remote.assert_not_called()

    async def test_deleted_native_question_is_not_restored_by_late_tool_result(self):
        self.local.return_value = "再见。"
        asked = user(await self.hear())
        tools = [{"type": "function", "function": {"name": "end_conversation", "parameters": {}}}]
        call = await self.ask([asked], tools)
        row, = self.rows()
        self.assertEqual(row["state"], "ended")
        self.history.remove(row["id"])
        tool = {"role": "tool", "tool_call_id": call["tool_calls"][0]["id"], "content": "ignored"}
        response = await self.ask([asked, call, tool], tools)
        self.assertTrue(response["content"])
        self.assertEqual(self.rows(), [])

    async def test_blocked_or_unauthorized_inputs_leave_no_transcript(self):
        invalid = {"Authorization": "Bearer wrong"}
        speech = await self.speech.post("/v1/audio/transcriptions", headers=invalid,
                                        files={"file": ("fake.wav", silence())})
        bad = await self.speech.post("/v1/audio/transcriptions", files={"file": ("fake.wav", b"not-wave")})
        chat = await self.chat.post("/v1/chat/completions", headers=invalid,
                                    json={"messages": [user("无权请求")]})
        self.assertEqual((speech.status_code, bad.status_code, chat.status_code), (401, 400, 401))
        self.assertEqual(self.rows(), [])
        self.local.assert_not_called()

    async def test_slow_fallback_only_records_winning_transcript(self):
        release = Event()
        def delayed(_):
            release.wait(2)
            return "迟到的回复"
        self.local.side_effect = delayed
        with patch.object(self.asr, "SLOW_SECONDS", 0.02):
            try:
                text = await self.hear()
                self.assertEqual(text, "早上好！")
            finally:
                release.set()
        answer = await self.ask([user(text)])
        row, = self.rows()
        self.assertEqual((row["text"], row["answer"], row["provider"]), (text, answer["content"], "deepseek"))
        self.assertTrue(row["fallback"])
        self.assertTrue(row["slow"])
        self.assert_private("迟到的回复")

    async def test_clearing_during_model_call_prevents_resurrection(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def delayed(*_):
            entered.set()
            await release.wait()
            return {"content": "迟到。"}
        with patch.object(self.app.state.router, "llm", side_effect=delayed):
            task = asyncio.create_task(self.ask([user(await self.hear())]))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.history.clear()
            finally:
                release.set()
                result = await task
        self.assertEqual(result["content"], "迟到。")
        self.assertEqual(self.rows(), [])

    async def test_pausing_affects_both_services_and_preserves_previous_turn(self):
        await self.ask([user(await self.hear())])
        before = self.rows()
        self.history.toggle(False)
        await self.ask([user(await self.hear())])
        self.assertEqual(self.rows(), before)
        self.history.toggle(True)
        await self.ask([user(await self.hear())])
        self.assertEqual(len(self.rows()), 2)

    async def test_unavailable_history_cannot_interrupt_voice(self):
        self.path.unlink()
        self.path.mkdir()
        self.assertEqual(await self.hear(), "你好。")
        response = await self.ask([user("你好。")])
        self.assertEqual(response["content"], "欢迎回来。")
        self.assertNotIn("你好。", self.stdout.getvalue())
        self.assertNotIn("欢迎回来。", self.stdout.getvalue())
