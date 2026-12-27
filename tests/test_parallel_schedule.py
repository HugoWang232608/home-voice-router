"""模拟慢设备、并发语音与关机，不访问实际 HA。"""
import asyncio
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent.router import Router
from agent.schedule_time import When
from agent.scheduler import Scheduler, Store, ZONE
from configuration import PERMISSIONS
from policy.validator import checked
from tests.fixtures import Fixtures
from tools.discovery import catalog


class ParallelScheduleTests(Fixtures, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(root / "jobs.db")
        self.addCleanup(self.store.close)
        self.now = datetime(2026, 12, 26, 7, 59, tzinfo=ZONE)
        self.router = Router({"path": "/mock"})
        self.locks = self.router.device_lock
        self.calls = []

    def add(self, key, seconds=1):
        plan = checked({"actions": [{"device": key, "op": "on"}]}, catalog())
        when = When(self.now + timedelta(seconds=seconds))
        return self.store.add(when, plan, self.now)[0]

    def worker(self, execute, seconds=1):
        worker = Scheduler(self.store, execute, self.locks, lambda: self.now)
        self.now += timedelta(seconds=seconds)
        return worker

    async def record(self, plan):
        self.calls.append(plan[0].device)

    async def test_slow_air_conditioner_does_not_make_light_miss_deadline(self):
        self.add("ac")
        self.add("lamp")
        light_started = asyncio.Event()

        async def execute(plan):
            await self.record(plan)
            if plan[0].device == "ac":
                try:
                    await asyncio.wait_for(light_started.wait(), 1)
                except TimeoutError:
                    pass
                self.now += timedelta(seconds=11)
            else:
                light_started.set()

        worker = self.worker(execute)
        await worker.tick()
        self.assertEqual(self.calls, ["ac", "lamp"])
        self.assertFalse(self.store.tasks())

    async def test_voice_busy_device_can_still_be_cancelled(self):
        ac = self.add("ac")
        self.add("lamp")
        worker = self.worker(self.record)

        async def voice_write(plan):
            self.assertEqual(plan[0].device, "ac")
            await worker.tick()
            self.assertEqual(self.calls, ["lamp"])
            self.assertEqual(self.store.tasks(), [ac])
            self.store.cancel([ac])

        self.router.run_plan = voice_write
        body = {"messages": [{"role": "user", "content": "关闭空调"}]}
        await asyncio.wait_for(self.router.turn(body), 2)
        await worker.tick()
        self.assertEqual(self.calls, ["lamp"])

    async def test_waiting_task_rechecks_permissions(self):
        self.add("ac")
        worker = self.worker(self.record)
        async with self.locks.hold([catalog()["ac"].owner]):
            await worker.tick()
            self.assertEqual(len(self.store.tasks()), 1)
        with patch.dict(PERMISSIONS, read_only_devices=[catalog()["ac"].parent]):
            await worker.tick()
        self.assertFalse(self.calls)
        self.assertFalse(self.store.tasks())

    async def test_same_owner_serial_and_concurrency_bounded(self):
        for key, seconds in (("ac", 1), ("ac", 2), ("lamp", 2), ("fan", 2)):
            self.add(key, seconds)
        active = set()
        counts = []

        async def execute(plan):
            owner = plan[0].entry.owner
            counts.append((len(active), owner in active))
            active.add(owner)
            await self.record(plan)
            await asyncio.sleep(0)
            active.remove(owner)

        with patch("agent.scheduler.MAX_PARALLEL", 2):
            await self.worker(execute, seconds=2).tick()
        self.assertEqual(self.calls[:2], ["ac", "lamp"])
        self.assertCountEqual(self.calls, ["ac", "ac", "lamp", "fan"])
        self.assertFalse(any(overlap for _, overlap in counts))
        self.assertEqual(max(n for n, _ in counts), 1)

    async def test_late_limit_is_inclusive_and_no_restart_replay(self):
        self.add("ac")
        self.add("lamp", 2)
        self.add("fan", 13)
        worker = self.worker(self.record, seconds=12)
        await worker.tick()
        self.assertEqual(self.calls, ["lamp"])
        self.now += timedelta(seconds=2)
        await self.worker(self.record, seconds=0).tick()
        self.assertEqual(self.calls, ["lamp"])
        self.assertFalse(self.store.tasks())

    async def test_run_keeps_polling_and_joins_on_cancel(self):
        self.add("ac")
        self.add("lamp", 2)
        started, done, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def execute(plan):
            await self.record(plan)
            if plan[0].device == "ac":
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    closed.set()
            else:
                done.set()

        scheduler = asyncio.create_task(self.worker(execute).run())
        try:
            await asyncio.wait_for(started.wait(), 2)
            self.now += timedelta(seconds=1)
            await asyncio.wait_for(done.wait(), 2)
            self.assertFalse(closed.is_set())
        finally:
            scheduler.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await scheduler
        self.assertTrue(closed.is_set())
        self.assertFalse(self.locks.busy([catalog()["ac"].owner]))
        self.assertEqual(self.calls, ["ac", "lamp"])

    async def test_multidevice_waiter_does_not_reserve_partial_lock(self):
        async def wait_for_both():
            async with self.locks.hold(iter(["fan", "ac", "fan"])):
                return True

        async with self.locks.hold(["ac"]):
            waiter = asyncio.create_task(wait_for_both())
            await asyncio.sleep(0)
            self.assertFalse(waiter.done())
            self.assertFalse(self.locks.busy(["fan"]))
        self.assertTrue(await asyncio.wait_for(waiter, 1))
        self.assertFalse(self.locks.busy(["fan", "ac"]))
