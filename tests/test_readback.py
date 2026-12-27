"""操作回读仅使用合成设备和模拟 MCP。"""
import unittest
from unittest.mock import AsyncMock, patch

from policy.validator import Request, checked
from tools import control, discovery
from tools.mcp import Failure, MCP


def device(domain, name, **caps):
    return discovery.Entry(f"{domain}.demo", domain, domain, name, name, "", caps, 0)


class ReadbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.lamp = device("light", "挂灯", supported_color_modes=["brightness"])
        self.fan = device("fan", "风扇")
        self.ac = device("climate", "空调", hvac_modes=["heat"], min_temp=16, max_temp=31)
        self.catalog = {"lamp": self.lamp, "ac": self.ac, "fan": self.fan}
        self.lookup = self.enterContext(patch.object(discovery, "catalog", return_value=self.catalog))
        self.mcp = AsyncMock(spec=MCP)

    async def test_delayed_state_retries_only_reads(self):
        action = Request("lamp", self.lamp, "on")
        self.mcp.call.side_effect = [
            {"entity_id": self.lamp.eid, "state": value} for value in ("unknown", "off", "on")
        ]
        with patch("tools.control.asyncio.sleep") as sleep:
            answer = await control.run(self.mcp, [action])
        self.assertEqual(answer, "挂灯已打开。")
        self.mcp.write.assert_awaited_once_with(action)
        self.mcp.call.assert_awaited_with("ha_get_state", {"entity_id": self.lamp.eid})
        self.assertEqual(self.mcp.call.await_count, 3)
        self.assertEqual(sleep.await_count, 2)

    async def test_mode_then_target_temperature(self):
        plan = checked({"actions": [{"device": "ac", "op": "heat"},
                                    {"device": "ac", "op": "temperature", "value": 26.5}]}, self.catalog)
        self.mcp.call.return_value = {"data": {"entity_id": self.ac.eid, "state": "heat",
                                              "attributes": {"temperature": 26.5, "current_temperature": 19}}}
        reply = await control.run(self.mcp, plan)
        self.assertIn("已开启制热", reply)
        self.assertIn("目标温度已设为26.5度", reply)
        self.assertEqual([method[0] for method in self.mcp.mock_calls], ["write", "call", "write", "call"])

    async def test_unconfirmed_stops_next_device(self):
        plan = [Request("lamp", self.lamp, "on"), Request("fan", self.fan, "off")]
        for entity, value in [(self.lamp, "off"), (self.lamp, "unavailable"), (self.fan, "on")]:
            with self.subTest(entity=entity.eid, value=value), patch("tools.control.asyncio.sleep"):
                self.mcp.reset_mock()
                self.mcp.call.return_value = {"entity_id": entity.eid, "state": value}
                reply = await control.run(self.mcp, plan)
                self.assertIn("未确认", reply)
                self.assertNotIn("已打开", reply)
                self.mcp.write.assert_awaited_once_with(plan[0])
                self.assertEqual(self.mcp.call.await_count, 3)

    async def test_read_timeout_and_write_failure(self):
        plan = [Request("lamp", self.lamp, "off"), Request("fan", self.fan, "off")]
        self.mcp.call.side_effect = TimeoutError
        self.assertIn("未确认", await control.run(self.mcp, plan))
        self.mcp.write.assert_awaited_once_with(plan[0])
        self.mcp.reset_mock()
        self.mcp.write.side_effect = Failure
        self.assertIn("未确认", await control.run(self.mcp, plan))
        self.mcp.write.assert_awaited_once_with(plan[0])
        self.mcp.call.assert_not_awaited()

    async def test_permission_changed_during_readback(self):
        plan = [Request("lamp", self.lamp, "off"), Request("fan", self.fan, "off")]
        self.lookup.side_effect = [self.catalog, {}]
        self.assertIn("权限已变化", await control.run(self.mcp, plan))
        self.mcp.write.assert_awaited_once_with(plan[0])
        self.mcp.call.assert_not_awaited()

    async def test_button_has_no_confirmable_state(self):
        self.catalog["button"] = device("button", "按钮")
        action = Request("button", self.catalog["button"], "press")
        reply = await control.run(self.mcp, [action])
        self.assertIn("已发送指令", reply)
        self.mcp.write.assert_awaited_once_with(action)
        self.mcp.call.assert_not_awaited()

    def test_numeric_scales_and_boolean_attributes(self):
        for domain, op, target, field, expected, wrong in [
            ("light", "brightness", 50, "brightness", 128, 50),
            ("media_player", "volume", 22, "volume_level", .22, 22),
            ("media_player", "mute", False, "is_volume_muted", False, 0),
            ("fan", "speed", 35, "percentage", 35, 30),
            ("climate", "temperature", 26, "temperature", 26, 23),
        ]:
            with self.subTest(op=op):
                action = Request(domain, device(domain, domain), op, target)
                self.assertTrue(control.verified_result(action, {"state": "on", "attributes": {field: expected}}))
                for observed in (wrong, None):
                    row = {"state": "on", "attributes": {field: observed}}
                    self.assertIsNone(control.verified_result(action, row))
        action = Request("lamp", self.lamp, "brightness", 50)
        self.assertIsNone(control.verified_result(action, {"state": "off", "attributes": {"brightness": 128}}))
