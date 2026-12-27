"""固定时间、临时任务库、模拟 HA 运行完整的预约与执行流程。"""
import asyncio
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from agent.scheduler import Scheduler, Store, ZONE, read_tasks
from configuration import DIALOGUE, IDS, PERMISSIONS, Invalid
from main import make_app
from tests.fixtures import Fixtures
from tools.discovery import catalog


class SchedulerTests(Fixtures, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "private" / "schedules.sqlite3"
        self.now = datetime(2026, 12, 26, 7, 55, tzinfo=ZONE)
        self.calls = []
        self.app = make_app({"token": "test", "path": "/test"}, httpx.MockTransport(self.mock))
        self.router = self.app.state.router
        self.start_worker()

    def start_worker(self):
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.worker = Scheduler(self.store, self.router.run_scheduled, self.router.device_lock, lambda: self.now)
        self.router.scheduler = self.worker

    def mock(self, request):
        self.assertEqual(str(request.url), "http://127.0.0.1:9584/test")
        packet = json.loads(request.content)
        if packet["method"] == "notifications/initialized":
            return httpx.Response(202)
        if packet["method"] == "initialize":
            data = {"protocolVersion": "2025-06-18"}
        else:
            params = packet["params"]
            self.calls.append(params["name"])
            self.assertEqual(params["arguments"]["entity_id"], IDS["ac"])
            if params["name"] == "ha_get_state":
                data = {"structuredContent": {"data": {"entity_id": IDS["ac"], "state": "cool"}}}
            else:
                self.assertEqual(params["name"], "ha_call_service")
                self.assertEqual(params["arguments"]["service"], "turn_on")
                data = {"structuredContent": {"success": True}}
        return httpx.Response(200, json={"id": packet["id"], "result": data})

    async def say(self, text):
        response = await self.router.turn({"messages": [{"role": "user", "content": text}]})
        return response["choices"][0]["message"]["content"]

    async def test_once_persist_and_only_execute_at_deadline(self):
        reply = await self.say("在早上八点打开空调")
        self.assertIn("已设置1号", reply)
        self.assertIn("12月26日08:00打开空调", reply)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(read_tasks(self.path)), 1)
        self.assertIn("未重复", await self.say("早上8点开空调"))
        self.store.close()
        self.start_worker()
        self.now += timedelta(minutes=4, seconds=59)
        await self.worker.tick()
        self.assertFalse(self.calls)
        self.now += timedelta(seconds=1)
        with redirect_stdout(StringIO()) as output:
            await self.worker.tick()
            await self.worker.tick()
        self.assertIn("status=verified", output.getvalue())
        self.assertNotIn(IDS["ac"], output.getvalue())
        self.assertEqual(self.calls, ["ha_call_service", "ha_get_state"])
        self.assertIn("没有定时任务", await self.say("有哪些定时任务"))

    async def test_repeat_weekend_then_cancel(self):
        self.assertIn("每周末", await self.say("周末早上八点打开空调"))
        self.now = self.now.replace(hour=8, minute=0)
        await self.worker.tick()
        self.assertEqual(self.store.tasks()[0].when.at.day, 27)
        self.now += timedelta(days=1)
        await self.worker.tick()
        self.assertEqual(self.store.tasks()[0].when.at.date(), self.now.date() + timedelta(days=6))
        self.assertIn("已取消", await self.say("取消一号定时任务"))
        self.now += timedelta(days=6)
        await self.worker.tick()
        self.assertEqual(self.calls, ["ha_call_service", "ha_get_state"] * 2)

    async def test_schedule_confirmation_queues_only_once(self):
        prompt = await self.say("明早八点打开热水器")
        self.assertIn("确认执行", prompt)
        self.assertIn("08:00", prompt)
        self.assertFalse(self.store.tasks())
        self.assertIn("已设置", await self.say("确认执行"))
        self.assertIn("没有待确认", await self.say("确认执行"))
        task, = self.store.tasks()
        self.assertEqual(task.parent, "热水器插座")
        self.assertEqual(task.when.at, self.now.replace(day=27, hour=8, minute=0))
        self.assertFalse(self.calls)

    async def test_cancel_schedule_confirmation(self):
        self.assertIn("确认执行", await self.say("明早八点打开热水器"))
        await self.say("取消")
        self.assertIn("没有待确认", await self.say("确认执行"))
        self.assertFalse(self.store.tasks())
        self.assertFalse(self.calls)

    async def test_schedule_revalidates_on_confirmation(self):
        self.assertIn("确认执行", await self.say("明早八点打开热水器"))
        with patch.dict(PERMISSIONS, deny_entities=["switch.socket"]):
            try:
                await self.say("确认执行")
            except Invalid:
                pass
        self.assertFalse(self.store.tasks())
        self.assertFalse(self.calls)
        self.assertIn("没有待确认", await self.say("确认执行"))

    @patch.dict(DIALOGUE, confirm_writes=False)
    async def test_direct_schedule_still_respects_permissions_and_time(self):
        with patch.dict(PERMISSIONS, read_only_devices=["热水器插座"]):
            await self.say("明早八点打开热水器")
        self.assertFalse(self.store.tasks())
        self.assertIn("已设置", await self.say("明早八点打开热水器"))
        task, = self.store.tasks()
        self.assertEqual(task.when.at, self.now.replace(day=27, hour=8, minute=0))
        self.assertFalse(self.calls)

    async def test_cancel_scopes_no_accidental_removal(self):
        await self.say("十分钟后打开空调")
        await self.say("每天晚上八点关空调")
        await self.say("工作日早上七点开灯")
        self.assertIn("共3个", await self.say("有哪些定时任务"))
        self.assertIn("共2个", await self.say("查看空调的定时任务"))
        self.assertIn("本次没有取消", await self.say("取消空调的定时任务"))
        for text in ("取消所有定时任务？", "不要取消二号定时任务", "取消定时任务", "取消不存在的定时任务"):
            await self.say(text)
            self.assertEqual(len(self.store.tasks()), 3)
        self.assertIn("已取消2号", await self.say("取消每天晚上八点关空调的定时任务"))
        self.assertIn("已取消1号", await self.say("取消空调的定时任务"))
        self.assertIn("已取消全部1个", await self.say("取消所有定时任务"))
        self.assertFalse(self.store.tasks())
        self.assertFalse(self.calls)

    async def test_conflicts_rejected_and_past_skipped(self):
        await self.say("每天早上八点开空调")
        self.assertIn("已有", await self.say("明早八点关空调"))
        await self.say("一分钟后关灯")
        self.now += timedelta(hours=2)
        self.start_worker()
        await self.worker.tick()
        self.assertFalse(self.calls)
        self.assertEqual(len(self.store.tasks()), 1)
        self.assertEqual(self.store.tasks()[0].when.at.day, 27)

    async def test_identity_and_permission_changes(self):
        await self.say("10秒后打开空调")
        self.now += timedelta(seconds=10)
        changed = catalog()
        changed["ac"] = replace(changed["ac"], owner="different-device")
        with patch("agent.scheduler.catalog", return_value=changed):
            await self.worker.tick()
        await self.say("10秒后打开空调")
        self.now += timedelta(seconds=10)
        with patch.dict(PERMISSIONS, {"read_only_devices": ["空调"]}):
            await self.worker.tick()
        self.assertFalse(self.calls)
        self.assertFalse(self.store.tasks())

    async def test_failed_write_not_retried_or_reported_success(self):
        await self.say("过十秒打开空调")
        self.now += timedelta(seconds=10)
        with patch("tools.mcp.MCP.write", side_effect=TimeoutError) as send, redirect_stdout(StringIO()) as log:
            await self.worker.tick()
            await self.worker.tick()
        send.assert_awaited_once()
        self.assertIn("status=TimeoutError", log.getvalue())
        self.assertNotIn("verified", log.getvalue())

    async def test_concurrent_workers_only_claim_once(self):
        await self.say("过30秒打开空调")
        self.now += timedelta(seconds=30)
        second = Store(self.path)
        self.addCleanup(second.close)
        other = Scheduler(second, self.router.run_scheduled, asyncio.Lock(), lambda: self.now)
        await asyncio.gather(self.worker.tick(), other.tick())
        self.assertEqual(self.calls, ["ha_call_service", "ha_get_state"])

    async def test_unsupported_and_mixed_commands_cannot_run_or_queue(self):
        for text in ("现在打开空调，半小时后关闭", "八点不要开空调", "明早八点能否开空调", "定时关灯",
                     "下班了再开空调", "回家就开空调", "午后开空调", "等我到家再开空调",
                     "八点开灯再关风扇", "八点开空调，九点关灯", "八点打开空调？", "睡前关灯",
                     "明早八点打开客厅空调", "早上八点打开它", "今天七点关灯", "八点空调调到50度"):
            with self.subTest(text=text):
                await self.say(text)
                self.assertFalse(self.store.tasks())
                self.assertFalse(self.calls)

    async def test_natural_temperature_and_power_phrases(self):
        self.assertIn("打开空调并调到26度", await self.say("明天早上八点打开空调并调到26度"))
        self.assertIn("关闭挂灯", await self.say("帮我设置个定时，10分钟后把灯关了"))
        self.assertEqual(len(self.store.tasks()), 2)
        self.assertFalse(self.calls)

    async def test_real_lifespan_with_isolated_file(self):
        app = make_app({"token": "test", "path": "/test"}, httpx.MockTransport(self.mock), schedule_path=self.path)
        send = AsyncMock()
        app.state.router.run_scheduled = send
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mock") as client:
                body = {"messages": [{"role": "user", "content": "一秒后打开空调"}]}
                result = await client.post("/v1/chat/completions", json=body)
                self.assertEqual(result.status_code, 401)
                self.assertFalse(self.store.tasks())
                result = await client.post("/v1/chat/completions", json=body, headers={"Authorization": "Bearer test"})
                self.assertIn("已设置", result.text)
                send.assert_not_awaited()
                async with asyncio.timeout(4):
                    while not send.await_count:
                        await asyncio.sleep(0.05)
                send.assert_awaited_once()
                self.assertFalse(self.store.tasks())
        self.assertIsNone(app.state.router.scheduler)
