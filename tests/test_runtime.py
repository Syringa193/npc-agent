"""运行时集成：即时输出、扇入、控制面、波前传播、预算（经场景装配）。"""

import tempfile
import unittest

from scenarios.harness import build
from npc_agent.inbound import direct_event
from npc_agent.shared.actions import Emote, Say
from npc_agent.shared.inputs import (
    DespawnRole,
    EventKind,
    PerceivedEvent,
    SetStartMode,
    StateUpdate,
    UpdateEdge,
)
from npc_agent.shared.llm_messages import LLMRequest, LLMResponse
from npc_agent.shared.start_mode import StartMode
from npc_agent.shared.turn import TurnCompleted


class _Silent:
    async def complete(self, request: LLMRequest) -> LLMResponse:
        return LLMResponse(text='{"say": null, "actions": [{"type": "emote", "name": "look"}]}')


class _Always:
    def __init__(self):
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        return LLMResponse(text='{"say": "话%d", "actions": []}' % self.calls)


class RuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def test_direct_reply_immediate_output(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)
            result = await h.pipeline.submit(direct_event("blacksmith", "你好"))
            self.assertIsNotNone(result)
            self.assertTrue(result.spoke)
            # 即时交付：submit 返回时动作已执行（无需单独 flush）
            self.assertTrue(any(isinstance(a, Say) for _, a in h.game.received))
            self.assertTrue(result.executed)

    async def test_silent_turn_still_dispatches_actions(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(_Silent(), save_dir=d)
            result = await h.pipeline.submit(direct_event("blacksmith", "你好"))
            self.assertFalse(result.spoke)
            self.assertTrue(any(isinstance(a, Emote) for _, a in h.game.received))

    async def test_submit_batch_fan_in(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)
            results = await h.pipeline.submit_batch(
                [direct_event("blacksmith", "你好"), direct_event("elder", "你好")]
            )
            self.assertTrue(all(r is not None for r in results))
            speakers = {rid for rid, _ in h.game.received}
            self.assertEqual(speakers, {"blacksmith", "elder"})

    async def test_state_update_routes_to_game(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)
            await h.pipeline.submit(StateUpdate({"time_of_day": "night"}))
            self.assertEqual(h.game.get_world_state()["time_of_day"], "night")

    async def test_start_mode_off_blocks(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)
            await h.pipeline.submit(SetStartMode("blacksmith", StartMode.OFF, "sleep"))
            result = await h.pipeline.submit(direct_event("blacksmith", "在吗"))
            self.assertIsNone(result)

    async def test_despawn_removes_role_runtime(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)
            await h.pipeline.submit(DespawnRole("blacksmith", "left"))
            self.assertIsNone(h.pipeline.runtime.get_role_runtime("blacksmith"))
            self.assertIsNone(await h.pipeline.submit(direct_event("blacksmith", "在吗")))

    async def test_update_edge(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)
            await h.pipeline.submit(UpdateEdge("blacksmith", "elder", {"can_activate": True}))
            self.assertIsNotNone(h.edges.edge("blacksmith", "elder"))
            await h.pipeline.submit(UpdateEdge("blacksmith", "elder"))
            self.assertIsNone(h.edges.edge("blacksmith", "elder"))

    async def test_wavefront_propagation(self):
        with tempfile.TemporaryDirectory() as d:
            completed = []
            h = await build(
                save_dir=d,
                graph_edit=lambda c: c.add("elder", "blacksmith", can_activate=True),
            )
            h.events.on_event(TurnCompleted, lambda e: completed.append(e.role_id))
            await h.pipeline.submit(direct_event("elder", "你好"))
            self.assertIn("elder", completed)
            self.assertIn("blacksmith", completed)

    async def test_budget_caps_wavefront(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(
                _Always(), save_dir=d, max_wavefront_steps=3,
                graph_edit=lambda c: (
                    c.add("elder", "blacksmith", can_activate=True),
                    c.add("blacksmith", "elder", can_activate=True),
                ),
            )
            await h.pipeline.submit(direct_event("elder", "起个话头"))
            self.assertEqual(h.pipeline.runtime.scheduler.steps, 3)

    async def test_perceived_event_low_salience_dropped(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)  # blacksmith threshold 0.7
            result = await h.pipeline.submit(
                PerceivedEvent("blacksmith", EventKind.WORLD_CHANGE, "小事", "world", {}, 0.2)
            )
            self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()