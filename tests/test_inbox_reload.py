"""信箱读取策略 + 运行中激活原地重载（不重新请求 scheduler）。"""

import asyncio
import tempfile
import unittest

from npc_agent.conversation.runtime.inbox import merge_all_inbox, one_at_a_time_inbox
from npc_agent.conversation.graph.messages import SpeechMessage
from npc_agent.conversation.runtime.role_state import RoleState
from npc_agent.inbound import direct_event
from npc_agent.shared.llm_messages import LLMRequest, LLMResponse
from npc_agent.shared.turn import TurnPhase, TurnQueued
from scenarios.harness import build


def _msg(source: str, seq: int, activate: bool = True) -> SpeechMessage:
    return SpeechMessage(source_id=source, text=source, seq=seq, activate=activate)


class InboxPolicyTest(unittest.TestCase):
    def _state(self) -> RoleState:
        state = RoleState("a")
        state.receive(_msg("b", 1))
        state.receive(_msg("c", 2))
        return state

    def test_inbox_is_ordered_queue_not_overwritten(self):
        state = self._state()
        self.assertEqual([m.source_id for m in state.inbox], ["b", "c"])

    def test_merge_all_consumes_everything(self):
        state = self._state()
        batch = state.consume_inbox(merge_all_inbox)
        self.assertEqual([m.source_id for m in batch], ["b", "c"])
        self.assertEqual(state.inbox, [])

    def test_one_at_a_time_consumes_first_activation_only(self):
        state = self._state()
        batch = state.consume_inbox(one_at_a_time_inbox)
        self.assertEqual([m.source_id for m in batch], ["b"])
        self.assertEqual([m.source_id for m in state.inbox], ["c"])
        self.assertTrue(state.inbox_has_activation)


class _GatedProvider:
    """第一次请求停在闸门上，让回合保持在运行态，便于触发原地重载。"""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        await self.gate.wait()
        return LLMResponse(text='{"say": "话%d", "actions": []}' % self.calls)


class InPlaceReloadTest(unittest.IsolatedAsyncioTestCase):
    async def test_steer_while_running_reloads_without_new_request(self):
        with tempfile.TemporaryDirectory() as d:
            provider = _GatedProvider()
            h = await build(provider, save_dir=d)
            queued: list[str] = []
            h.events.on_event(TurnQueued, lambda e: queued.append(e.role_id))
            role_runtime = h.pipeline.runtime.get_role_runtime("elder")

            first = asyncio.create_task(h.pipeline.submit(direct_event("elder", "第一句")))
            for _ in range(200):
                if role_runtime.turn.phase is TurnPhase.REQUESTING_LLM:
                    break
                await asyncio.sleep(0.005)
            self.assertIs(role_runtime.turn.phase, TurnPhase.REQUESTING_LLM)

            # 运行中收到新的直接对话：原地重载，不新建调度请求。
            second = asyncio.create_task(h.pipeline.submit(direct_event("elder", "第二句")))
            await asyncio.sleep(0.02)
            provider.gate.set()

            result = await second
            await first
            self.assertIsNotNone(result)
            self.assertEqual(provider.calls, 2)  # 两次 API 尝试，同一许可
            self.assertNotIn("elder", queued)  # 没有重新排队
            elder_says = [a for rid, a in h.game.received if rid == "elder"]
            self.assertEqual(len(elder_says), 1)  # 只提交一次（重载断在提交前）


if __name__ == "__main__":
    unittest.main()