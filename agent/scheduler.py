"""本机持久化定时队列。到期时先在事务中领取，再重新校验并下发一次。"""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
import time

from agent.schedule_time import When
from configuration import DATA_DIR, ZONE, Invalid
from policy.validator import checked
from tools.discovery import catalog


DATABASE = DATA_DIR / "schedules.sqlite3"
GRACE_SECONDS = 10
MAX_PARALLEL = 4


def local_now():
    return datetime.now(ZONE)


@dataclass(frozen=True)
class Task:
    id: int
    when: When
    parent: str
    label: str
    actions: list[dict]
    identities: list[str]

    @property
    def description(self):
        return f"{self.id}号任务，{self.when.label}{self.label}"

    def plan(self):
        current = catalog()
        plan = checked({"actions": self.actions}, current)
        if (not plan or any(step.op == "status" or step.entry.parent != self.parent for step in plan)
                or self.identities != [step.entry.ident() for step in plan]):
            raise Invalid("定时设备的身份或权限已变化。")
        return plan


def from_row(row):
    task_id, due, days, parent, label, actions, identities = row
    return Task(task_id, When(datetime.fromtimestamp(due, ZONE), tuple(json.loads(days))),
                parent, label, json.loads(actions), json.loads(identities))


def overlaps(first, second):
    if first.at.time() != second.at.time():
        return False
    if not first.weekdays and not second.weekdays:
        return first.at.date() == second.at.date()
    left = first.weekdays or (first.at.weekday(),)
    right = second.weekdays or (second.at.weekday(),)
    return bool(set(left).intersection(right))


def next_time(when, now):
    for offset in range(8):
        candidate = datetime.combine(now.date() + timedelta(days=offset), when.at.time(), ZONE)
        if candidate.weekday() in when.weekdays and candidate > now:
            return candidate
    raise Invalid("无效的重复日期。")


class Store:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
        finally:
            os.close(descriptor)
        self.db = sqlite3.connect(path, timeout=1)
        self.db.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, due INTEGER NOT NULL, days TEXT NOT NULL,
            parent TEXT NOT NULL, label TEXT NOT NULL, actions TEXT NOT NULL, identities TEXT NOT NULL)""")
        self.db.execute("CREATE INDEX IF NOT EXISTS upcoming ON jobs(due)")

    def close(self):
        self.db.close()

    def tasks(self):
        return [from_row(row) for row in self.db.execute("SELECT * FROM jobs ORDER BY due,id")]

    def add(self, when, plan, now):
        if when.at <= now:
            raise Invalid("指定时间已过，未创建任务。")
        if not plan or any(step.op == "status" or step.entry.parent != plan[0].entry.parent for step in plan):
            raise Invalid("每个定时任务只能控制一台设备。")
        actions = [dict(device=step.device, op=step.op, value=step.value) for step in plan]
        parent = plan[0].entry.parent
        identities = [step.entry.ident() for step in plan]
        label = describe(plan)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for existing in self.tasks():
                if existing.parent != parent or not overlaps(existing.when, when):
                    continue
                if (existing.when == when and existing.actions == actions and existing.identities == identities):
                    return existing, False
                raise Invalid(f"该设备在同一时间已有{existing.id}号任务，请先取消或换个时间。")
            cursor = self.db.execute(
                "INSERT INTO jobs(due,days,parent,label,actions,identities) VALUES(?,?,?,?,?,?)",
                (int(when.at.timestamp()), json.dumps(when.weekdays), parent, label,
                 json.dumps(actions), json.dumps(identities)))
            return Task(cursor.lastrowid, when, parent, label, actions, identities), True

    def cancel(self, selected):
        with self.db:
            for task in selected:
                removed = self.db.execute("DELETE FROM jobs WHERE id=? AND due=?",
                                          (task.id, int(task.when.at.timestamp())))
                if removed.rowcount != 1:
                    raise Invalid("任务已变化，请重新查询。")

    def due(self, now):
        for row in self.db.execute("SELECT * FROM jobs WHERE due<=? ORDER BY due,id", (now.timestamp(),)):
            yield from_row(row)

    def claim(self, now, candidate=None):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if candidate is None:
                row = self.db.execute("SELECT * FROM jobs WHERE due<=? ORDER BY due,id LIMIT 1",
                                      (now.timestamp(),)).fetchone()
            else:
                # 只领取选中且仍到期的这一轮。被取消、被另一进程领取或已推进到下次时都跳过。
                row = self.db.execute("SELECT * FROM jobs WHERE id=? AND due=? AND due<=?",
                                      (candidate.id, int(candidate.when.at.timestamp()), now.timestamp())).fetchone()
            if row is None:
                return None
            task = from_row(row)
            if task.when.weekdays:
                due = next_time(task.when, now)
                self.db.execute("UPDATE jobs SET due=? WHERE id=?", (int(due.timestamp()), task.id))
            else:
                self.db.execute("DELETE FROM jobs WHERE id=?", (task.id,))
            return task


def describe(plan):
    name = plan[0].entry.parent
    if plan[-1].op == "temperature":
        mode = {"heat": "制热", "cool": "制冷"}.get(plan[0].op, "")
        operation = "打开空调并调到" if plan[0].op == "on" else f"把空调调到{mode}"
        return f"{operation}{plan[-1].value:g}度"
    if len(plan) == 1:
        action = plan[0]
        if action.op in ("on", "off"):
            return ("打开" if action.op == "on" else "关闭") + name
        field = {"volume": "音量", "speed": "风速", "brightness": "亮度"}.get(action.op)
        if field:
            return f"把{name}{field}调到{action.value:g}%"
    return "，".join(step.label() for step in plan)


def read_tasks(path):
    path = Path(path)
    if not path.exists():
        return []
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return [from_row(row) for row in connection.execute("SELECT * FROM jobs ORDER BY due,id")]
    finally:
        connection.close()


class Scheduler:
    def __init__(self, store, execute, lock, clock=local_now):
        self.store, self.execute, self.lock, self.clock = store, execute, lock, clock
        self.started = clock()

    def _missed(self, task, now):
        return task.when.at < self.started or (now - task.when.at).total_seconds() > GRACE_SECONDS

    def _candidate(self):
        now = self.clock()
        snapshot = None
        for task in self.store.due(now):
            if isinstance(self.lock, asyncio.Lock):
                # 兼容仍在传入单锁的调用方。
                return None if self.lock.locked() else (task, None)
            if self._missed(task, now):
                return task, set()
            try:
                # 每轮选取仅取一次快照，避免逐个扫描繁忙设备时重复读取 HA 注册表。
                if snapshot is None:
                    snapshot = catalog()
                owners = {snapshot[action["device"]].owner for action in task.actions}
            except (Invalid, KeyError, TypeError):
                # 领取后会再次核验。未锁定任何设备的任务绝不会下发。
                return task, set()
            if not self.lock.busy(owners):
                return task, owners
        return None

    async def _drain(self):
        # 只领取能立即执行的任务，繁忙设备的任务留在队列内，仍可查询及取消。
        while candidate := self._candidate():
            target, owners = candidate
            gate = self.lock if owners is None else self.lock.hold(owners)
            async with gate:
                now = self.clock()
                task = self.store.claim(now, target)
                if task is None:
                    continue
                if self._missed(task, now):
                    status = "missed"
                else:
                    try:
                        plan = task.plan()
                        if owners is not None and owners != {step.entry.owner for step in plan}:
                            raise Invalid("定时设备的身份已变化。")
                        async with asyncio.timeout(18):
                            await self.execute(plan)
                        status = "verified"
                    except Exception as exc:
                        status = type(exc).__name__
                print(time.strftime("%F %T"), "SCHEDULE_RUN", f"id={task.id} status={status}", flush=True)
            await asyncio.sleep(0)

    async def tick(self):
        async with asyncio.TaskGroup() as group:
            for _ in range(MAX_PARALLEL):
                group.create_task(self._drain())

    async def _worker(self):
        while True:
            try:
                await self._drain()
            except Exception as exc:
                print("SCHEDULE_ERROR", type(exc).__name__, flush=True)
                await asyncio.sleep(10)
            await asyncio.sleep(0.5)

    async def run(self):
        print("SCHEDULE_READY", ZONE.key, flush=True)
        # 独立轮询使后到期的其他设备不必等待上一批完成。退出时一并取消并回收所有 worker。
        async with asyncio.TaskGroup() as group:
            for _ in range(MAX_PARALLEL):
                group.create_task(self._worker())
