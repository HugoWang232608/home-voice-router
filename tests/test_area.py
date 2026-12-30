from tests.fixtures import Fixtures
import unittest, json, tempfile
from unittest.mock import patch
from pathlib import Path
import httpx
from tools import discovery as a
from agent.planner import inventory, choice_map
from policy.validator import checked
from router import Router
from configuration import DIALOGUE, Invalid


class RoomTests(Fixtures, unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.cat = a.catalog()
        self.calls = []
        self.args = []
        self.states = {}
        self.voice = Router({"token": "test", "path": "/test", "deepseek_key": "mock"}, httpx.MockTransport(self.mock))

    def mock(self, req):
        x = json.loads(req.content)
        if req.url.host == "api.deepseek.com":
            for entry in self.cat.values():
                self.assertNotIn(entry.eid, str(x))
            reply = {"tool_calls": [{"function": {"name": "room_plan", "arguments": json.dumps({"actions": self.args})}}]}
            return httpx.Response(200, json={"choices": [{"message": reply}]})
        self.assertEqual(req.url.host, "127.0.0.1")
        if x["method"] == "notifications/initialized":
            return httpx.Response(202)
        if x["method"] == "initialize":
            item = {"protocolVersion": "2025-06-18"}
        else:
            p = x["params"]
            args = p["arguments"]
            self.calls.append(args)
            ids = args["entity_id"]
            if isinstance(ids, list):
                self.assertEqual(p["name"], "ha_get_state")
                self.assertTrue(set(ids) <= {e.eid for e in self.cat.values()})
                rows = {eid: {"entity_id": eid, "state": "21.5"} for eid in ids}
                return httpx.Response(200, json={"id": x["id"], "result": {"structuredContent": {"states": rows}}})
            self.assertIn(ids, [e.eid for e in self.cat.values()])
            if p["name"] == "ha_get_state":
                state = "45" if "humid" in args["entity_id"] else "21.5"
                state, attributes = self.states.get(args["entity_id"], (state, {"current_temperature": 23}))
                payload = {"entity_id": args["entity_id"], "state": state, "attributes": attributes}
                item = {"structuredContent": {"data": payload}}
            else:
                self.assertEqual(p["name"], "ha_call_service")
                item = {"structuredContent": {"success": True}}
        return httpx.Response(200, json={"id": x["id"], "result": item})

    async def say(self, s):
        ans = await self.voice.turn({"messages": [{"role": "user", "content": s}], "tools": [{"type": "function", "function": {"name": "end_conversation"}}]})
        return ans["choices"][0]["message"]["content"]

    def key(self, name, part, d):
        return next(k for k, e in self.cat.items() if e.parent == name and part in e.name and e.domain == d)

    def test_registry(self):
        self.assertEqual({e.parent for e in self.cat.values()}, set(a.NAMES.values()))
        self.assertNotIn("switch.ha_mcp_server_access", [e.eid for e in self.cat.values()])
        payload = inventory(self.cat)
        for entry in self.cat.values():
            self.assertNotIn(entry.eid, payload)

    async def test_air(self):
        self.assertIn("21.5度", await self.say("通过空气净化器，看一下我房间里的温度和湿度。"))
        self.assertEqual(len(self.calls), 2)
        self.assertIn("估算的室内湿度是45%", await self.say("那看一下空调的温湿度吧。"))
        self.assertEqual(len(self.calls), 4)
        self.assertTrue(all(list(x) == ["entity_id"] for x in self.calls))

    async def test_power(self):
        power = self.key("空气净化器", "开关", "switch")
        self.states[self.cat[power].eid] = ("on", {})
        self.assertIn("已打开", await self.say("打开净化器"))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[0]["domain"], "switch")
        self.assertEqual(self.calls[0]["entity_id"], self.cat[power].eid)

    async def test_other(self):
        self.assertIn("家里", await self.say("打开客厅的空气净化器"))
        self.assertFalse(self.calls)

    async def test_confirm(self):
        k = self.key("热水器插座", "开关 开关", "switch")
        self.args = [{"device": self.cat[k].title.replace(" ", ""), "op": "on"}]
        self.states[self.cat[k].eid] = ("on", {})
        prompt = await self.say("打开热水器")
        self.assertIn("确认执行", prompt)
        self.assertFalse(self.calls)
        result = await self.say(f"最近对话历史：\n用户：打开热水器\n助手：{prompt}\n当前用户：确认执行。")
        self.assertIn("热水器插座已打开", result)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[0]["service"], "turn_on")
        self.assertEqual(self.calls[1], {"entity_id": self.cat[k].eid})

    @patch.dict(DIALOGUE, confirm_writes=False)
    async def test_direct_write_and_old_confirmation(self):
        k = self.key("热水器插座", "开关 开关", "switch")
        self.args = [{"device": self.cat[k].title.replace(" ", ""), "op": "on"}]
        self.states[self.cat[k].eid] = ("on", {})
        reply = await self.say("打开热水器")
        self.assertIn("热水器插座已打开", reply)
        self.assertEqual(self.calls[0]["service"], "turn_on")
        self.assertEqual(self.calls[1], {"entity_id": self.cat[k].eid})
        await self.say("最近对话历史：\n用户：打开热水器\n助手：" + reply + "\n当前用户：确认执行。")
        self.assertEqual(len(self.calls), 2)

    async def test_change(self):
        k = self.key("热水器插座", "开关 开关", "switch")
        self.args = [{"device": self.cat[k].title.replace(" ", ""), "op": "off"}]
        prompt = await self.say("关闭热水器")
        self.assertIn("确认执行", prompt)
        self.cat.pop(k)
        with patch.object(a, "catalog", return_value=self.cat):
            result = await self.say(f"最近对话历史：\n用户：关闭热水器\n助手：{prompt}\n当前用户：确认执行。")
            self.assertIn("已停止", result)
        self.assertFalse(self.calls)

    @patch.dict(DIALOGUE, confirm_writes=False)
    async def test_direct_change(self):
        k = self.key("热水器插座", "开关 开关", "switch")
        self.args = [{"device": self.cat[k].title.replace(" ", ""), "op": "off"}]
        updated = self.cat.copy()
        updated.pop(k)
        with patch.object(a, "catalog", side_effect=[self.cat, updated]):
            result = await self.say("关闭热水器")
            self.assertIn("已停止", result)
        self.assertFalse(self.calls)

    async def test_other_devices(self):
        reports = {
            "speed": ("on", {"percentage": 35}),
            "fan_mode": ("heat", {"fan_mode": "三档"}),
            "kelvin": ("on", {"color_temp_kelvin": 3300}),
            "select": ("睡眠", {}),
            "volume": ("idle", {"volume_level": 0.22}),
            "off": ("off", {}),
        }
        for device, part, domain, op, value, svc in [
            ("风扇", "风扇", "fan", "speed", 35, "set_percentage"),
            ("空调", "空调", "climate", "fan_mode", "三档", "set_fan_mode"),
            ("挂灯", "灯", "light", "kelvin", 3300, "turn_on"),
            ("空气净化器", "空气净化器 模式", "select", "select", "睡眠", "select_option"),
            ("智能音箱", "音箱", "media_player", "volume", 22, "volume_set"),
            ("充电站", "C1开关", "switch", "off", None, "turn_off")]:
            k = self.key(device, part, domain)
            self.args = [dict(device=next(label for label, key in choice_map(self.cat).items() if key == k), op=op, value=value)]
            self.calls.clear()
            self.states[self.cat[k].eid] = reports[op]
            prompt = await self.say("修改" + device)
            self.assertIn("确认执行", prompt)
            self.assertFalse(self.calls)
            ans = await self.say(f"最近对话历史：\n用户：修改{device}\n助手：{prompt}\n当前用户：确认执行。")
            self.assertNotIn("未确认", ans)
            self.assertEqual(len(self.calls), 2)
            self.assertEqual(self.calls[0]["service"], svc)
            self.assertEqual(self.calls[0]["entity_id"], self.cat[k].eid)
            self.assertEqual(self.calls[1], {"entity_id": self.cat[k].eid})

    async def test_router(self):
        for text in ("路由器连接了多少台设备", "路由器有几个联网的设备"):
            self.calls.clear()
            await self.say(text)
            self.assertEqual(len(self.calls), 1)
            self.assertIn("connected_device_number", self.calls[0]["entity_id"])

    def test_malicious(self):
        for item in [dict(device="ac", op="on", data={"entity_id": "all"}), dict(device="all", op="on"),
                     dict(device="ac", op="temperature", value=32), dict(device="lamp", op="brightness", value=True),
                     dict(device="ac", op="turn_on"), dict(device="fan", op="preset_mode", value="test"),
                     dict(device=self.key("路由器", "连接设备数", "sensor"), op="on"),
                     dict(device=self.key("智能音箱", "执行文本指令", "notify"), op="press")]:
            with self.assertRaises(Invalid):
                checked({"actions": [item]}, self.cat)

    def test_registry_changes(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(a, "CONFIG", Path(folder)):
            folder = Path(folder)
            (folder / ".storage").mkdir()
            (folder / ".ha_mcp").mkdir()
            vis = folder / ".ha_mcp/entity_visibility.json"
            vis.write_text(json.dumps(dict(enabled=True, enforce=True, allow_areas=[a.AREA], deny_entity_ids=["switch.deny"])))
            def write(k, n, rows):
                (folder / ".storage" / ("core." + k + "_registry")).write_text(json.dumps({"data": {n: rows}}))
            write("area", "areas", [dict(id=a.AREA, name="示例之家")])
            write("device", "devices", [dict(id="a", area_id=a.AREA, name="屋内"), dict(id="b", area_id="else", name="屋外")])
            write("entity", "entities", [dict(entity_id="switch.test", device_id="a"), dict(entity_id="switch.deny", device_id="a"),
                dict(entity_id="switch.moved", device_id="a", area_id="else"), dict(entity_id="switch.outside", device_id="b"),
                dict(entity_id="switch.disabled", device_id="a", disabled_by="user")])
            self.assertEqual([e.eid for e in a.catalog().values()], ["switch.test"])
            vis.unlink()
            with self.assertRaises(Invalid): a.catalog()
