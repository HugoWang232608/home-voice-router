"""本机管理界面数据层。只管理定时队列和偏好，不连接模型或下发设备操作。"""
from contextlib import closing
from datetime import datetime
import hmac
import json
from pathlib import Path
import re
import secrets
import sqlite3

from agent import intents, preferences, schedule_actions, schedule_commands, scheduler
from agent.router import OUTSIDE, QUESTION
from agent.schedule_time import parse_time
from configuration import DIALOGUE, Invalid
from tools import control, discovery


_KEY = secrets.token_bytes(32)
STALE_TASK = "任务预览已失效，请重新预览。"
STALE_MEMORY = "记忆已变化，请刷新后重试。"
TEXT_PREFIX = {"name": "我的昵称是", "drink": "我喜欢的饮品是", "music": "我喜欢的音乐是"}


def _revision(*fields):
    return hmac.digest(_KEY, json.dumps(fields).encode(), "sha256").hex()


def _summary(when, parent, label):
    repeat = re.sub(r"\d\d:\d\d(:\d\d)?$", "", when.label) if when.weekdays else "仅一次"
    return dict(due=int(when.at.timestamp()), device=parent, label=label, repeat=repeat,
                description=when.label + label)


def _task(task):
    return dict(id=task.id, **_summary(task.when, task.parent, task.label))


async def _compile(text, anchor):
    if not isinstance(text, str) or not text.strip() or len(text) > 160:
        raise Invalid(intents.SCHEDULE_UNSUPPORTED)
    raw = preferences.compact(text)
    if (OUTSIDE.search(raw) or OUTSIDE.search(intents.normalize(raw)) or QUESTION.search(raw)
            or re.search(r"别|不|取消|删除|禁止|如果|假如|假设|提醒|能否|解释|举例|意思|定时任务怎么", raw)
            or preferences.requested(raw) or schedule_commands.classify(raw)):
        raise Invalid(intents.SCHEDULE_UNSUPPORTED)
    when, action = parse_time(raw, anchor)
    plan = await schedule_actions.resolve(action, discovery.catalog())
    steps = [(step.device, step.entry.ident(), step.op, step.value) for step in plan]
    # 绑定预览时钟。确认「十分钟后」时不能悄悄改动已展示的执行时间。
    stamp = f"{round(anchor.timestamp() * 1_000_000):014x}"
    signature = _revision("task", stamp, text, when.at.isoformat(), when.weekdays, steps)
    return when, plan, stamp + signature[:50]


def _enabled():
    if not DIALOGUE["local_memory"]:
        raise Invalid("本机记忆已关闭。")


def _check_slot(slot):
    _enabled()
    if not isinstance(slot, str) or slot not in preferences.LABELS:
        raise Invalid("未知的记忆类别。")


class AdminData:
    def __init__(self, tasks_path=scheduler.DATABASE, memory_path=preferences.DATABASE):
        self.tasks_path = Path(tasks_path)
        self.memory_path = Path(memory_path)

    def tasks(self):
        return [_task(task) for task in scheduler.read_tasks(self.tasks_path)]

    async def preview_task(self, text):
        when, plan, revision = await _compile(text, scheduler.local_now())
        return dict(revision=revision, **_summary(when, plan[0].entry.parent, scheduler.describe(plan)))

    async def create_task(self, text, revision):
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision):
            raise Invalid(STALE_TASK)
        now = scheduler.local_now()
        stamp = int(revision[:14], 16)
        if not 0 <= round(now.timestamp() * 1_000_000) - stamp <= 300_000_000:
            raise Invalid(STALE_TASK)
        anchor = datetime.fromtimestamp(stamp / 1_000_000, scheduler.ZONE)
        when, plan, expected = await _compile(text, anchor)
        if not hmac.compare_digest(revision, expected):
            raise Invalid(STALE_TASK)
        for step in plan:
            control.resolve(step)
        with closing(scheduler.Store(self.tasks_path)) as store:
            task, created = store.add(when, plan, scheduler.local_now())
            return dict(created=created, task=_task(task))

    def cancel_task(self, task_id, due):
        if type(task_id) is not int or type(due) is not int or not self.tasks_path.exists():
            raise Invalid(STALE_TASK)
        with closing(scheduler.Store(self.tasks_path)) as store:
            for task in store.tasks():
                if task.id == task_id and int(task.when.at.timestamp()) == due:
                    store.cancel([task])  # 删除时 Store 也核对到期时间，避免误删下一轮。
                    return
        raise Invalid("任务已变化，请刷新后重试。")

    def memory(self):
        _enabled()
        if not self.memory_path.exists():
            return []
        uri = self.memory_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            rows = {k: (v, identity) for k, v, identity in
                    db.execute("SELECT slot,value,identity FROM preferences")}
        items = []
        for slot, label in preferences.LABELS.items():
            if slot not in rows:
                continue
            value, identity = rows[slot]
            revision = _revision(slot, value, identity)
            if slot in preferences.SLOTS:
                if not isinstance(value, str) or not re.fullmatch(r"\d{1,3}(?:\.5)?", value):
                    raise Invalid("本机偏好数值无效。")
                value += preferences.SLOTS[slot][3]
            else:
                value = preferences.safe_noun(value)
            items.append(dict(slot=slot, label=label, value=value, revision=revision))
        return items

    def _write(self, command, revision):
        slot = command.slot
        if not isinstance(revision, str) or not re.fullmatch(r"(?:[0-9a-f]{64})?", revision):
            raise Invalid(STALE_MEMORY)
        cat = discovery.catalog() if command.kind == "save" and slot in preferences.SLOTS else {}
        with closing(preferences.Store(self.memory_path)) as store:
            # 持锁复核旧值，Store.handle 在本连接的同一事务里提交写入。
            store.db.execute("BEGIN IMMEDIATE")
            row = store.db.execute("SELECT value,identity FROM preferences WHERE slot=?", (slot,)).fetchone()
            expected = _revision(slot, *row) if row else ""
            if not hmac.compare_digest(revision, expected) or (not row and command.kind == "forget"):
                raise Invalid(STALE_MEMORY)
            store.handle(command, cat)

    def save(self, slot, value, revision):
        _check_slot(slot)
        if not isinstance(value, str) or not 1 <= len(value) <= 12 or OUTSIDE.search(value):
            raise Invalid("请检查记忆内容。")
        if slot in preferences.SLOTS:
            if not re.fullmatch(r"[0-9]{1,3}(?:\.[05])?", value):
                raise Invalid("请只输入数字，不需要单位。")
            phrase = "我的" + preferences.LABELS[slot] + "是" + value + preferences.SLOTS[slot][3]
        else:
            phrase = TEXT_PREFIX[slot] + preferences.safe_noun(value)
        command = preferences.parse("记住" + phrase)
        if command.kind != "save" or command.slot != slot:
            raise Invalid("请检查记忆内容。")
        self._write(command, revision)

    def forget(self, slot, revision):
        _check_slot(slot)
        self._write(preferences.Command("forget", slot), revision)
