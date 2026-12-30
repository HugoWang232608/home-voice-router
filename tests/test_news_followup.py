"""新闻追问按实际播报顺序选取资料。搜索、模型和家庭设备均使用测试替身。"""
import asyncio
import json
import unittest
from unittest.mock import patch

import httpx

from agent import intents, news
from agent.router import Busy, Router
from configuration import DIALOGUE, Invalid
from tests.fixtures import Fixtures
from tests.test_followup import messages
from tools.mcp import MCP


NEWS = "今天有什么科技新闻"
DETAIL = "第二条详细说说"
PRIVATE = ("这是私有聊天标记", "这是私有回复标记")
SEARCH, CHAT = "/v1/tools/search", "/chat/completions"


def tool(name, args):
    return {"tool_calls": [{"id": "demo", "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}


class NewsFollowupTests(Fixtures, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(DIALOGUE, web_fast=True, web_search=True, web_cache_seconds=90))
        self.enterContext(patch.object(MCP, "write", side_effect=AssertionError("新闻问答不能控制设备")))
        self.router = Router({"path": "/mock", "deepseek_key": "test"}, httpx.MockTransport(self.respond))
        self.requests = []
        # 搜索结果还包含未播报的第三条，前两条的播报顺序与搜索顺序相反。
        self.results = [
            dict(title="深海采样", summary="深潜器取回玄武岩样本", site_name="海岸晚报",
                 url="https://example.org/ocean"),
            dict(title="星图发布", summary="星表收录数万颗恒星", site_name="星海周刊",
                 url="https://example.org/space"),
            dict(title="芯片大会", summary="厂商展示新芯片", site_name="芯片快讯"),
        ]
        self.items = [{"text": "新星图发布", "sources": [2]}, {"text": "深潜器完成采样", "sources": [1]}]
        self.reply = None

    def respond(self, request):
        self.assertEqual(request.url.host, "api.deepseek.com")
        path, body = request.url.path, json.loads(request.content)
        self.requests.append((path, body))
        if path == SEARCH:
            return httpx.Response(200, json={"results": self.results})
        self.assertEqual(path, CHAT)
        if self.reply is not None:
            reply = self.reply
        elif not any(p == SEARCH for p, _ in self.requests):
            reply = tool("web_search", {"query": "今日科技新闻"})
        else:
            reply = {"content": json.dumps({"items": self.items}, ensure_ascii=False)}
        return httpx.Response(200, json={"choices": [{"message": reply}]})

    async def ask(self, text, *history, packed=True):
        response = await self.router.turn({"messages": messages(text, history, packed)})
        message = response["choices"][0]["message"]
        self.assertFalse(message.get("tool_calls"))
        self.assertTrue(message["content"])
        return message["content"]

    async def briefing(self, packed=True):
        answer = await self.ask(NEWS, PRIVATE, packed=packed)
        self.assertLess(answer.index("第一条"), answer.index("第二条"))
        self.assertLess(answer.index("新星图发布"), answer.index("深潜器完成采样"))
        for raw in ("sources", "items", "https://", "芯片大会"):
            self.assertNotIn(raw, answer)
        self.assertEqual(sum(p == SEARCH for p, _ in self.requests), 1)
        self.requests.clear()
        self.reply = {"content": "深潜器带回了玄武岩样本。"}
        return NEWS, answer

    async def check_detail(self, turn, packed):
        detail = await self.ask(DETAIL, PRIVATE, turn, packed=packed)
        self.assertEqual(detail, self.reply["content"])
        self.assertEqual([p for p, _ in self.requests], [CHAT])
        sent = self.requests[0][1]
        self.assertFalse(sent.get("tools"))
        payload = str(sent["messages"])
        self.assertIn("玄武岩", payload)
        for hidden in (*PRIVATE, "星图", "恒星", "星海周刊", "芯片大会", "可用实体清单"):
            self.assertNotIn(hidden, payload)
        self.requests.clear()
        source = await self.ask("来源呢", turn, (DETAIL, detail), packed=packed)
        self.assertIn("海岸晚报", source)
        self.assertNotIn("星海周刊", source)
        self.assertNotIn("https://", source)
        self.assertFalse(self.requests)

    async def test_speaker_selects_spoken_order_and_keeps_active_source(self):
        await self.check_detail(await self.briefing(), packed=True)

    async def test_standard_messages_with_model_selected_search(self):
        with patch.dict(DIALOGUE, web_fast=False):
            await self.check_detail(await self.briefing(packed=False), packed=False)

    async def test_cached_answer_still_has_its_sources(self):
        turn = await self.briefing()
        self.assertEqual(await self.ask(NEWS), turn[1])
        self.assertFalse(self.requests)
        source = await self.ask("第一条是哪家媒体报道的", turn)
        self.assertIn("星海周刊", source)
        self.assertNotIn("海岸晚报", source)
        self.assertFalse(self.requests)

    async def test_unspoken_result_is_not_a_third_story(self):
        turn = await self.briefing()
        reply = await self.ask("第三条详细说说", turn)
        self.assertNotIn("芯片", reply)
        self.assertFalse(self.requests)

    async def test_no_publisher_or_url_never_borrows_another_story_source(self):
        self.results[1].update(site_name="", url="")
        turn = await self.briefing()
        source = await self.ask("第一条是哪家媒体报道的", turn)
        for site in ("星海周刊", "海岸晚报", "芯片快讯"):
            self.assertNotIn(site, source)
        self.assertFalse(self.requests)

    async def test_missing_or_unrelated_history_cannot_select_old_stories(self):
        turn = await self.briefing()
        for previous in ((), (("你好", "你好呀"),), ((NEWS, "另一轮的新闻播报。"),),
                         (turn, ("空调开着吗", "空调已关闭。"))):
            with self.subTest(previous=previous):
                answer = await self.ask(DETAIL, *previous)
                self.assertNotIn("玄武岩", answer)
                self.assertFalse(self.requests)

    async def test_ended_conversation_cannot_reuse_an_old_history(self):
        turn = await self.briefing()
        await self.ask("结束对话", turn)
        answer = await self.ask(DETAIL, turn)
        self.assertNotIn("玄武岩", answer)
        self.assertFalse(self.requests)

    async def test_home_planning_does_not_receive_news(self):
        turn = await self.briefing()
        self.reply = {"content": "请说明要操作的设备。"}
        await self.ask("帮我准备睡觉", turn)
        self.assertEqual([p for p, _ in self.requests], [CHAT])
        sent = self.requests[0][1]
        self.assertIn("room_plan", str(sent["tools"]))
        for hidden in ("深潜器", "星图", "玄武岩", "海岸晚报", "example.org"):
            self.assertNotIn(hidden, str(sent))

    async def test_forged_home_call_in_detail_is_never_dispatched(self):
        turn = await self.briefing()
        self.reply = tool("room_plan", {"actions": [{"device": "lamp", "op": "off"}]})
        with patch.object(self.router, "execute_plan", side_effect=AssertionError("不允许执行")):
            try:
                await self.ask(DETAIL, turn)
            except Invalid:
                pass
        self.assertEqual([p for p, _ in self.requests], [CHAT])
        self.assertFalse(self.requests[0][1].get("tools"))

    async def test_session_id_mismatch_with_exact_same_history(self):
        original = await self.router.turn({"session_id": "speaker-a", "messages": messages(NEWS, (), False)})
        turn = NEWS, original["choices"][0]["message"]["content"]
        self.requests.clear()
        self.reply = {"content": "深潜器带回了玄武岩样本。"}
        followup = messages(DETAIL, [turn], False)
        response = await self.router.turn({"session_id": "speaker-b", "messages": followup})
        self.assertNotIn("玄武岩", response["choices"][0]["message"]["content"])
        self.assertFalse(self.requests)
        response = await self.router.turn({"session_id": "speaker-a", "messages": followup})
        self.assertIn("玄武岩", response["choices"][0]["message"]["content"])
        self.assertEqual([p for p, _ in self.requests], [CHAT])

    async def test_incomplete_previous_turn_cannot_recover_sources(self):
        question, answer = await self.briefing()
        for history in ([{"role": "user", "content": question}],
                        [{"role": "assistant", "content": answer}],
                        [{"role": "user", "content": question},
                         {"role": "assistant", "content": answer[:len(answer)//2]}]):
            with self.subTest(history=history):
                reply = await self.router.turn({"messages": history + [{"role": "user", "content": DETAIL}]})
                self.assertNotIn("玄武岩", reply["choices"][0]["message"]["content"])
                self.assertFalse(self.requests)

    async def test_disabling_shared_cache_keeps_same_conversation_followups(self):
        with patch.dict(DIALOGUE, web_cache_seconds=0):
            await self.check_detail(await self.briefing(), packed=True)

    async def test_search_disabled_does_not_disclose_prior_briefing(self):
        turn = await self.briefing()
        with patch.dict(DIALOGUE, web_search=False):
            for question in (DETAIL, "第一条是哪家媒体报道的"):
                reply = await self.ask(question, turn)
                for hidden in ("星海周刊", "海岸晚报", "玄武岩", "深潜器", "新星图"):
                    self.assertNotIn(hidden, reply)
        self.assertFalse(self.requests)

    async def test_invalid_source_index_never_wraps_or_exposes_json(self):
        self.items = [{"text": "未核实的报道", "sources": [0, 77]}]
        reply = await self.ask(NEWS)
        for internal in ("items", "sources", "https://", "{", "}"):
            self.assertNotIn(internal, reply)
        self.requests.clear()
        source = await self.ask("第一条是哪家媒体报道的", (NEWS, reply))
        for site in ("星海周刊", "海岸晚报", "芯片快讯", "sources"):
            self.assertNotIn(site, source)
        self.assertFalse(self.requests)

    async def test_schedule_cancel_uses_task_order_not_story_order(self):
        from unittest.mock import Mock

        turn = await self.briefing()
        self.router.scheduler = Mock()
        store = self.router.scheduler.store
        tasks = [Mock(description="预约一"), Mock(description="预约二")]
        store.tasks.return_value = tasks
        await self.ask("取消第二条定时任务", turn)
        store.cancel.assert_called_once_with([tasks[1]])
        self.assertFalse(self.requests)

    async def test_expired_session_cannot_replay_a_matching_transcript(self):
        turn = await self.briefing()
        later = news.time.monotonic() + news.TTL + 1
        with patch("agent.news.time") as clock:
            clock.monotonic.return_value = later
            answer = await self.ask(DETAIL, turn)
        self.assertIn("先让我播报", answer)
        self.assertFalse(self.requests)

    async def test_late_web_result_cannot_restore_ended_conversation(self):
        started, release = asyncio.Event(), asyncio.Event()
        original = self.router.web_reply

        async def delayed(*args):
            started.set()
            await release.wait()
            return await original(*args)

        with patch.object(self.router, "web_reply", side_effect=delayed):
            task = asyncio.create_task(self.ask(NEWS))
            try:
                await asyncio.wait_for(started.wait(), 2)
                await self.ask("结束对话")
            finally:
                release.set()
                answer = await task
        self.assertIn("深潜器", answer)
        self.requests.clear()
        self.assertIn("先让我播报", await self.ask(DETAIL, (NEWS, answer)))
        self.assertFalse(self.requests)

    async def test_rejected_request_preserves_current_news(self):
        turn = await self.briefing()
        async with self.router.web_lock:
            with self.assertRaises(Busy):
                await self.ask(DETAIL, turn)
        self.assertIn("海岸晚报", await self.ask("第二条的来源", turn))
        self.assertFalse(self.requests)

    async def test_same_clarification_alone_cannot_identify_anonymous_session(self):
        turn = await self.briefing()
        invalid = "第三条详细说说"
        answer = await self.ask(invalid, turn)
        self.assertIn("第几条", answer)
        self.assertIn("先让我播报", await self.ask("第二条的来源", (invalid, answer)))
        self.assertFalse(self.requests)

    async def test_anonymous_correction_and_switching_between_stories(self):
        turn = await self.briefing()
        invalid = "第一、二条的来源"
        answer = await self.ask(invalid, turn)
        self.assertIn("第几条", answer)
        history = [turn, (invalid, answer)]
        for question, source in (("第2条的出处呢", "海岸晚报"), ("上一条的来源", "星海周刊"),
                                 ("那最后一条是谁报道的", "海岸晚报")):
            answer = await self.ask(question, *history)
            self.assertIn(source, answer)
            history.append((question, answer))
        self.assertFalse(self.requests)

    def test_new_query_or_non_news_intent_does_not_trigger_a_detail(self):
        for text in ("新闻播报", "新闻播报一下", "播报新闻", "你是谁", "关灯", "取消第二条定时任务"):
            for active in (True, False):
                with self.subTest(text=text, active=active):
                    self.assertIsNone(news.followup(intents.normalize(text), active))

    async def test_new_topic_invalidates_previous_matching_history(self):
        turn = await self.briefing()
        await self.ask("你好", turn)
        self.requests.clear()
        self.assertIn("先让我播报", await self.ask(DETAIL, turn))
        self.assertFalse(self.requests)

    async def test_identified_session_can_use_last_pair_for_source_only(self):
        async def send(question, *history):
            body = {"conversation_id": "a", "messages": messages(question, history, False)}
            return (await self.router.turn(body))["choices"][0]["message"]["content"]
        speech = await send(NEWS)
        self.reply = {"content": "这次采集到了玄武岩。"}
        detail = await send(DETAIL, (NEWS, speech))
        self.requests.clear()
        self.assertIn("海岸晚报", await send("来源呢", (DETAIL, detail)))
        self.assertFalse(self.requests)

    def test_sources_numbered_across_search_and_fetch_in_same_response(self):
        rows = []
        news.label({"results": [{"site": "甲报"}, {"site": "乙报"}]}, rows)
        fetched = news.label({"url": "https://example.org/a", "content": "详文"}, rows)
        self.assertEqual(fetched["source_id"], 3)
        story = news.parse('{"items":[{"text":"新进展","sources":[2,3,2]}]}', rows).stories[0]
        self.assertEqual(news.source_answer(story), "这条新闻的来源是乙报、example.org。")
