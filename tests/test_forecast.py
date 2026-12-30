from datetime import datetime
import unittest
from unittest.mock import AsyncMock, patch

from agent.router import Router
from agent.scheduler import ZONE
from tools.discovery import Entry
from tools.mcp import MCP


class Forecast(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sensor = Entry("sensor.daily", "weather", "forecast", "Weather Station", "逐日预报", "", {}, 0)
        self.enterContext(patch("tools.discovery.catalog", return_value={sensor.key(): sensor}))
        self.enterContext(patch("agent.router.local_now", return_value=datetime(2026, 12, 31, 23, tzinfo=ZONE)))
        self.row = dict(entity_id=sensor.eid, state="7d Available", last_updated="2026-12-31T14:00:00Z",
                        attributes={"daily": [dict(fxDate="2027-01-01", tempMin=-3, tempMax=2.5,
                                                    textDay="晴", textNight="多云")]})
        self.read = self.enterContext(patch.object(MCP, "call", new_callable=AsyncMock, return_value=self.row))
        self.router = Router(dict(path="/test", deepseek_key="dummy"))
        self.router.llm = AsyncMock(return_value={"content": "原流程"})

    async def ask(self, text):
        r = await self.router.turn({"messages": [{"role": "user", "content": text}],
                                    "tools": [{"type": "function", "function": {"name": "get_weather"}}]})
        return r["choices"][0]["message"]["content"]

    async def test_rollover(self):
        self.assertEqual(await self.ask("明天天气怎么样？"), "本地明天白天晴，夜间多云，气温零下3到2.5度。")
        self.router.llm.assert_not_called()
        self.read.assert_awaited_once_with("ha_get_state", {"entity_id": "sensor.daily"})

    async def test_bad_data(self):
        self.assertEqual(await self.ask("后天天气"), "原流程")
        self.row["last_updated"] = "2026-12-30T01:00:00Z"
        self.assertEqual(await self.ask("明天天气"), "原流程")
        self.read.side_effect = TimeoutError
        self.assertEqual(await self.ask("明天天气"), "原流程")

    async def test_scoped_questions(self):
        for text in ("明天上海天气怎么样", "明早八点天气如何", "明天会下雨吗",
                     "最近对话历史：\n用户：上海天气怎样\n助手：晴。\n当前用户：明天天气怎么样"):
            self.assertEqual(await self.ask(text), "原流程")
        self.read.assert_not_called()
