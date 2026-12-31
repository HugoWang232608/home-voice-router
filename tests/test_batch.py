import unittest
from unittest.mock import AsyncMock, patch

from agent import intents, timing
from agent.router import Router
from tools import control, discovery
from tools.mcp import MCP, Failure


class BatchWeather(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cat, self.rows = {}, {}
        units = ("°C", "%", "", "km/h", "", "", "")
        values = ("-2.5", "60.0", "阴", "7.4", "森林火险蓝色预警 (共3条)", "寒冷", "良 (88)")
        for i, (name, unit, value) in enumerate(zip(intents.INTENTS["sensor_queries"]["天气预报"]["fields"],
                                                    units, values)):
            eid = f"sensor.test_{i}"
            entry = discovery.Entry(eid, "owner", eid, "Weather Station", name, unit, {}, 0)
            self.cat[entry.key()] = entry
            self.rows[eid] = dict(entity_id=eid, state=value)
        self.catalog = self.enterContext(patch.object(discovery, "catalog", return_value=self.cat))
        self.plan = intents.direct("天气预报", self.cat)
        self.read = self.enterContext(patch.object(MCP, "call", new_callable=AsyncMock))
        self.read.return_value = {"data": {"states": self.rows}}
        self.router = Router(dict(path="/test", deepseek_key="mock"))
        self.router.summarize = AsyncMock(return_value="模型结果")

    async def test_local_weather(self):
        with timing.trace():
            t = timing.active.get()
            result = await self.router.turn({"messages": [{"role": "user", "content": "今天天气怎么样"}]})
        text = result["choices"][0]["message"]["content"]
        self.assertTrue(text.startswith("现在是阴天，室外温度零下2.5度，"), text)
        for part in ("零下2.5度", "60%", "阴", "7.4公里", "森林火险蓝色预警 (共3条)", "寒冷", "良，指数88"):
            self.assertIn(part, text)
        self.assertEqual(t.route, "sensor")
        self.router.summarize.assert_not_called()
        self.read.assert_awaited_once()
        self.assertEqual(self.read.await_args.args[1]["entity_id"], list(self.rows))

    async def test_weather_separates_sky_from_outdoor_temperature(self):
        for sky, prefix in (("阴", "现在是阴天"), ("阴天", "现在是阴天"), ("阴转小雨", "现在阴转小雨"),
                            ("晴", "现在是晴天"), ("多云", "现在多云")):
            with self.subTest(sky=sky):
                self.rows["sensor.test_2"]["state"] = sky
                result = await self.router.sensor_speech(self.plan, "天气")
                text = result["choices"][0]["message"]["content"]
                self.assertTrue(text.startswith(prefix + "，室外温度零下2.5度，"), text)
                self.assertNotIn("外阴", text)
        self.router.summarize.assert_not_called()

    async def test_weather_model_wording(self):
        self.rows["sensor.test_2"]["state"] = "Overcast"
        self.router.summarize.return_value = "现在室外阴，气温零下3度。"
        result = await self.router.sensor_speech(self.plan, "天气")
        self.assertEqual(result["choices"][0]["message"]["content"], "现在天气为阴，气温零下3度。")

        self.router.summarize.return_value = "请将温度计放在室外阴凉处。"
        result = await self.router.sensor_speech(self.plan, "天气")
        self.assertEqual(result["choices"][0]["message"]["content"], self.router.summarize.return_value)

    async def test_native_weather_wording(self):
        self.router.llm = AsyncMock(return_value={"content": "明天室外阴转小雨，建议带伞。"})
        result = await self.router.native_result([
            {"role": "user", "content": "明天天气怎么样"},
            {"role": "assistant", "tool_calls": [{"id": "a", "function": {"name": "get_weather"}}]},
            {"role": "tool", "tool_call_id": "a", "content": "阴转小雨"},
        ])
        self.assertEqual(result["choices"][0]["message"]["content"], "明天天气为阴转小雨，建议带伞。")

    async def test_invalid_rows(self):
        self.rows["sensor.test_0"]["entity_id"] = "sensor.other"
        self.rows["sensor.test_1"]["state"] = "unknown"
        del self.rows["sensor.test_2"]
        result = await control.execute(MCP("", None), self.plan)
        self.assertEqual(result.outcome, "partial")
        self.assertEqual(result.text.count("查不到"), 3)
        self.assertNotIn("-2.5", result.text)
        self.assertIsNone(result.spoken)

    async def test_scope_change_before_request(self):
        self.catalog.return_value = {}
        result = await control.execute(MCP("", None), self.plan)
        self.assertEqual(result.outcome, "blocked")
        self.read.assert_not_called()

    async def test_no_writes_or_repeat_after_timeout(self):
        self.read.side_effect = TimeoutError
        result = await control.execute(MCP("", None), self.plan)
        self.assertEqual(result.outcome, "unavailable")
        self.read.assert_awaited_once()

    async def test_old_server(self):
        self.read.side_effect = [Failure(), *self.rows.values()]
        result = await control.execute(MCP("", None), self.plan)
        self.assertEqual(result.outcome, "ok")
        self.assertEqual(self.read.await_count, 8)
        self.assertIn("森林火险", result.text)

    async def test_nonstandard_units_use_original_path(self):
        self.rows["sensor.test_3"]["attributes"] = {"unit_of_measurement": "m/s"}
        await self.router.sensor_speech(self.plan, "天气")
        self.router.summarize.assert_awaited_once()
        self.assertIn("7.4m/s", self.router.summarize.await_args.args[0])
