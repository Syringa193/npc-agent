"""接口层入站闸门：拒绝事件不得进入对话历史或模型。"""

import tempfile
import unittest
from dataclasses import replace

from conversation.types import InboundDrop, LLMRequest, LLMResponse, StateUpdate
from conversation.turn_events import EventDropped
from inbound import direct_event
from tests.support.harness import build as build_scenario


class CountingProvider:
    """统计模型调用次数。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回一句固定台词。"""
        self.calls += 1
        return LLMResponse(text='{"say": "话", "actions": []}')


class BoundaryTest(unittest.IsolatedAsyncioTestCase):
    """入站 boundary 与 runtime 的接线。"""

    async def test_rejected_event_never_enters_conversation(self):
        """gate 拒绝后不记录观察、不调 provider，并发出丢弃事实。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingProvider()
            h = await build_scenario(provider, save_dir=directory)
            seen = []
            dropped = []
            api = h.pipeline.interface_api()
            api.on_event_received(lambda event: seen.append(event) or False)
            h.events.on_event(EventDropped, dropped.append)

            result = await h.pipeline.submit(
                direct_event(
                    "blacksmith", {"text": "不该进入"}, source_id="player"
                )
            )

            self.assertIsNone(result)
            self.assertEqual(len(seen), 1)
            self.assertEqual(provider.calls, 0)
            self.assertEqual(h.pipeline.get_role_history("blacksmith"), ())
            self.assertEqual([event.reason for event in dropped], ["inbound_gate_rejected"])
            api.close()

    async def test_middleware_transforms_and_drops_all_signals(self):
        """输入中间件可变换感知与状态信号，也可带原因丢弃。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingProvider()
            h = await build_scenario(provider, save_dir=directory)
            dropped = []
            h.events.on_event(EventDropped, dropped.append)
            api = h.pipeline.interface_api()

            def middleware(event):
                """变换两种内置信号，并丢弃指定文本。"""
                if isinstance(event, StateUpdate):
                    return StateUpdate({"rewritten": True})
                if event.payload.get("text") == "drop":
                    return InboundDrop(event, "blocked_by_middleware")
                return replace(
                    event,
                    payload={**event.payload, "text": "rewritten"},
                )

            api.on_inbound_middleware(middleware)
            await h.pipeline.submit(StateUpdate({"original": True}))
            self.assertTrue(h.game.get_world_state()["rewritten"])
            await h.pipeline.submit(
                direct_event(
                    "blacksmith", {"text": "hello"}, source_id="player"
                )
            )
            await h.pipeline.submit(
                direct_event(
                    "blacksmith", {"text": "drop"}, source_id="player"
                )
            )

            history = h.pipeline.get_role_history("blacksmith")
            self.assertEqual(
                [
                    entry.payload.get("text")
                    for entry in history
                    if entry.kind == "observation"
                ],
                ["rewritten"],
            )
            self.assertEqual(provider.calls, 1)
            self.assertEqual(
                [event.reason for event in dropped],
                ["blocked_by_middleware"],
            )
            api.close()

    async def test_gate_covers_state_update(self):
        """边界闸门同样可以拒绝廉价状态更新。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingProvider(), save_dir=directory)
            api = h.pipeline.interface_api()
            api.on_event_received(lambda event: False)
            await h.pipeline.submit(StateUpdate({"blocked": True}))
            self.assertNotIn("blocked", h.game.get_world_state())
            api.close()
