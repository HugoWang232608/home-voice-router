"""Configuration and policy regression tests. No real network or user settings."""
from copy import deepcopy
from contextlib import redirect_stdout
import io
import sys
from unittest.mock import patch
import unittest
import yaml

import configuration as cfg
from agent import intents, planner
from policy.validator import checked
from tests.fixtures import Fixtures
from tools import discovery
import main


class ConfigTests(Fixtures, unittest.TestCase):

    def test_validate_bad_alias(self):
        devices = deepcopy(cfg.DEVICES)
        devices["aliases"]["挂灯"].append("空调")
        with self.assertRaisesRegex(ValueError, "冲突"):
            cfg.validate(devices, cfg.PERMISSIONS, cfg.INTENTS, cfg.DIALOGUE)

    def test_duplicate_yaml(self):
        with self.assertRaises(ValueError):
            yaml.load("model: first\nmodel: second", Loader=cfg.UniqueLoader)

    def test_conflicting_dialogue(self):
        dialogue = dict(cfg.DIALOGUE, confirm=cfg.DIALOGUE["stop"][0])
        with self.assertRaises(ValueError):
            cfg.validate(cfg.DEVICES, cfg.PERMISSIONS, cfg.INTENTS, dialogue)

    def test_web_search_config(self):
        self.assertIs(cfg.DIALOGUE["web_search"], True)
        for change, marker in [({"web_search": "yes"}, "true 或 false"),
                               ({"web_search": 1}, "true 或 false")]:
            with self.subTest(change=change):
                with self.assertRaisesRegex(ValueError, marker):
                    cfg.validate(cfg.DEVICES, cfg.PERMISSIONS, cfg.INTENTS, dict(cfg.DIALOGUE, **change))

    def test_extra_alias(self):
        with patch.dict(intents.DEVICE_WORDS, {"挂灯": ["桌面灯"]}):
            plan = intents.direct("打开桌面灯", discovery.catalog())
            self.assertEqual((plan[0].device, plan[0].op), ("lamp", "on"))

    def test_only_read(self):
        with patch.dict(cfg.PERMISSIONS, read_only_devices=["挂灯"]):
            cat = discovery.catalog()
            with self.assertRaises(cfg.Invalid):
                intents.direct("开灯", cat)
            self.assertEqual(intents.direct("灯开了吗", cat)[0].op, "status")

    def test_deny_entity(self):
        with patch.dict(cfg.PERMISSIONS, deny_entities=[cfg.IDS["lamp"]]):
            self.assertNotIn("lamp", discovery.catalog())

    def test_custom_sensor(self):
        plan = intents.direct("查下房间气候", discovery.catalog())
        self.assertEqual([q.op for q in plan], ["status", "status"])

    def test_model_cannot_supply_internal_ids(self):
        cat = discovery.catalog()
        key = next(k for k in cat if k.startswith("e"))
        with self.assertRaises(cfg.Invalid):
            planner.model_plan('{"actions":[{"device":"' + key + '","op":"status"}]}', cat, planner.choice_map(cat))

    def test_short_limit(self):
        with patch.dict(cfg.PERMISSIONS, max_reads=1):
            with self.assertRaises(cfg.Invalid):
                intents.direct("房间气候", discovery.catalog())

    def test_check_offline(self):
        with (patch.object(sys, "argv", ["main.py", "--check"]), patch("main.uvicorn.run") as start,
              patch("main.load_settings") as secrets, redirect_stdout(io.StringIO())):
            main.main()
            start.assert_not_called()
            secrets.assert_not_called()


class PreviewTests(Fixtures, unittest.IsolatedAsyncioTestCase):
    async def test_no_network(self):
        from agent.preview import explain
        with patch("httpx.AsyncClient.send", side_effect=AssertionError("网络调用")) as send:
            for text, marker in [("关灯","本地操作预览"),("查一下房间气候","本地只读查询"),
                                 ("你能看见路由器的哪些状态？","连接设备数"),
                                 ("看下现在有哪些设备开着。","设备总览"),("讲个故事","交给模型判断"),
                                 ("帮我打开客厅的灯","只管理")]:
                self.assertIn(marker, await explain(text))
            send.assert_not_called()
