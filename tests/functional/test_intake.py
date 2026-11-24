"""intake 默认插件：显著度/冷却与温和接收。"""

import asyncio
import tempfile
import unittest

from inbound import BroadcastAdapter, EngineEvent
from tests.support.harness import build as build_scenario
from conversation.types import LLMRequest, LLMResponse


class CountingProvider:
    """统计调用次数并返回递增台词。"""

    def __init__(self) -> None:
        """初始化调用计数与放行闸门。"""
        self.calls = 0
        self.gate = asyncio.Event()
        self.gate.set()

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """等待放行后返回一句话。"""
        self.calls += 1
        await self.gate.wait()
        return LLMResponse(text='{"say": "话", "actions": []}')


class IntakeTest(unittest.IsolatedAsyncioTestCase):
    """激活裁决的默认行为。"""

    async def test_below_threshold_records_without_turn(self):
        """低于显著度阈值：只记录观察，不调模型。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingProvider()
            h = await build_scenario(
                provider,
                save_dir=directory,
                intake_overrides={
                    "blacksmith": {"threshold": 0.9, "cooldown_seconds": 0}
                },
            )
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "远处传来鸟叫", "salience": 0.1},
                source_id="world",
            )
            self.assertIsNone(result)
            self.assertEqual(provider.calls, 0)
            history = h.pipeline.get_role_history("blacksmith")
            self.assertIn(
                "远处传来鸟叫",
                [entry.payload.get("text") for entry in history],
            )

    async def test_cooldown_rejects_second_ambient_event(self):
        """冷却期内第二条环境事件不激活。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingProvider()
            h = await build_scenario(
                provider,
                save_dir=directory,
                intake_overrides={
                    "blacksmith": {
                        "threshold": 0.0,
                        "cooldown_seconds": 3600,
                    }
                },
            )
            first = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "第一声", "salience": 0.9},
                source_id="world",
            )
            self.assertIsNotNone(first)
            second = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "第二声", "salience": 0.9},
                source_id="world",
            )
            self.assertIsNone(second)
            self.assertEqual(provider.calls, 1)

    async def test_urgent_broadcast_replaces_running_turn(self):
        """payload.urgent 的广播在忙时顶替，而不是延迟到提交后。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingProvider()
            provider.gate.clear()
            h = await build_scenario(provider, save_dir=directory)
            first = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "第一句"},
                    source_id="player",
                    intent="reply",
                )
            )
            await asyncio.sleep(0.05)
            adapter = BroadcastAdapter(lambda event: ["blacksmith"])
            events = adapter.adapt(
                EngineEvent(
                    source_id="world",
                    payload={"text": "紧急变化", "urgent": True},
                )
            )
            second = asyncio.create_task(h.pipeline.submit_batch(events))
            await asyncio.sleep(0.05)
            self.assertEqual(provider.calls, 2)
            provider.gate.set()
            self.assertIsNone(await first)
            self.assertIsNotNone((await second)[0])
            await h.pipeline.wait_idle()

    async def test_direct_address_bypasses_salience(self):
        """直接对话不受显著度阈值限制。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingProvider()
            h = await build_scenario(
                provider,
                save_dir=directory,
                intake_overrides={
                    "blacksmith": {"threshold": 1.0, "cooldown_seconds": 0}
                },
            )
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好", "salience": 0.0},
                source_id="player",
                intent="reply",
            )
            self.assertIsNotNone(result)
            self.assertEqual(provider.calls, 1)
