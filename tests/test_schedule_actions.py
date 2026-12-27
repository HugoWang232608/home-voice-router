"""定时动作测试使用合成可见性配置和模拟模型。"""
import json
import unittest
from unittest.mock import AsyncMock, patch

from agent.schedule_actions import resolve
from configuration import INTENTS, PERMISSIONS, Invalid
from tests.fixtures import Fixtures
from tools.discovery import catalog


def proposal(device="fan", op="speed", value=30):
    row = {"device": device, "op": op, "value": value}
    return {"tool_calls": [{"function": {"name": "room_plan", "arguments": json.dumps({"actions": [row]})}}]}


class ScheduleActionsTests(Fixtures, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cat = catalog()

    async def test_offline_power(self):
        llm = AsyncMock()
        for text, parent, op in (
            ("打开空调", "空调", "on"), ("请把空调关机", "空调", "off"),
            ("打开电风扇", "风扇", "on"), ("请帮我把风扇关掉", "风扇", "off"),
            ("开灯", "挂灯", "on"), ("关闭屏幕挂灯", "挂灯", "off"),
            ("开净化器", "空气净化器", "on"), ("把空净关闭", "空气净化器", "off"),
            ("开启热水器", "热水器插座", "on"), ("热水器插座关掉", "热水器插座", "off"),
        ):
            with self.subTest(text=text):
                plan = await resolve(text, self.cat, llm)
                self.assertEqual([(step.entry.parent, step.op) for step in plan], [(parent, op)])
                self.assertEqual(plan[0].service()["service"], "turn_" + op)
        llm.assert_not_awaited()

    async def test_offline_mode_temperature_and_brightness(self):
        for text, actions in (
            ("请帮我把空调调到制热二十六度", [("heat", None), ("temperature", 26)]),
            ("空调制冷26.5度", [("cool", None), ("temperature", 26.5)]),
            ("空调二十六点五度", [("temperature", 26.5)]),
            ("打开空调26度", [("on", None), ("temperature", 26)]),
            ("请打开空调制热到26度", [("heat", None), ("temperature", 26)]),
            ("把挂灯亮度调到百分之五十", [("brightness", 50)]),
            ("请把灯亮度调至30%", [("brightness", 30)]),
            ("让净化器切到睡眠模式", [("select", "睡眠")]),
        ):
            with self.subTest(text=text):
                plan = await resolve(text, self.cat)
                self.assertEqual([(step.op, step.value) for step in plan], actions)

    async def test_ambiguous_commands_rejected_before_model(self):
        llm = AsyncMock(return_value=proposal("ac", "on", None))
        for text in ("", "打开它", "空调", "空调开了吗", "空调开机？", "查看空调状态",
                     "别打开空调", "不要开空调", "取消打开空调", "我说的是打开空调",
                     "打开客厅的灯", "打开卧室空调", "开台灯", "现在开空调", "马上开空调",
                     "开空调然后关闭", "开空调和灯", "风扇风速调到30%再开灯",
                     "八点开空调", "晚些开灯", "开一小时空调", "打开空调，30分钟后关闭",
                     "再调高一点", "开空调33度", "空调22.3度", "风扇风速调到120%"):
            with self.subTest(text=text), self.assertRaises(Invalid):
                await resolve(text, self.cat, llm)
        llm.assert_not_awaited()

    async def test_current_permissions_and_uniqueness(self):
        with patch.dict(PERMISSIONS, {"read_only_devices": ["空调", "热水器插座", "风扇"]}):
            for text in ("开空调", "开热水器", "风扇风速调到30%"):
                with self.assertRaises(Invalid):
                    await resolve(text, self.cat, AsyncMock(return_value=proposal()))
        duplicate = next(entry for entry in self.cat.values() if entry.parent == "热水器插座")
        with self.assertRaises(Invalid):
            await resolve("开热水器", {**self.cat, "duplicate": duplicate})
        with patch.dict(INTENTS["rewrites"], {"不要开灯": "开灯"}), self.assertRaises(Invalid):
            await resolve("不要开灯", self.cat)

    async def test_model_handles_one_device_and_preserves_units(self):
        for text, device, op, value in (
            ("请把电风扇风速调到百分之三十", "fan", "speed", 30),
            ("让风扇吹自然风", "fan", "preset_mode", "自然风"),
            ("空调风速调到三档", "ac", "fan_mode", "三档"),
            ("把音箱音量调到20%", "智能音箱", "volume", 20),
        ):
            with self.subTest(text=text):
                llm = AsyncMock(return_value=proposal(device, op, value))
                plan = await resolve(text, self.cat, llm)
                self.assertEqual(plan, await resolve(text, self.cat))
                self.assertEqual([(step.op, step.value) for step in plan], [(op, value)])
                messages, tools = llm.await_args.args
                self.assertEqual([tool["function"]["name"] for tool in tools], ["room_plan"])
                props = tools[0]["function"]["parameters"]["properties"]["actions"]["items"]["properties"]
                self.assertEqual(props["device"]["enum"], [device])
                self.assertEqual(props["op"]["enum"], [op])
                for entry in self.cat.values():
                    self.assertNotIn(entry.eid, str((messages, tools)))

    async def test_untrusted_model_response(self):
        for reply in (None, {}, {"tool_calls": []}, {"tool_calls": [{"function": {"name": "web_search"}}]},
                      {"tool_calls": proposal()["tool_calls"] * 2},
                      proposal("lamp", "on", None), proposal("fan", "off", None),
                      proposal("fan", "speed", 50), proposal("fan", "status", None)):
            with self.subTest(reply=reply), self.assertRaises(Invalid):
                await resolve("风扇风速调到30%", self.cat, AsyncMock(return_value=reply))
