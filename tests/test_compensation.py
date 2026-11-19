"""补偿合同：CompensationNeeded 三类事实（output_failed / tool_side_effect / despawn_postcommit）。"""

import tempfile
import unittest

from npc_agent.conversation.role import Role, RoleCard, RoleProfile
from npc_agent.conversation.role.agent_loop import run_agent_loop
from npc_agent.conversation.role.hooks import RoleHooks
from npc_agent.conversation.runtime.output_gateway import OutputGateway
from npc_agent.conversation.runtime.plan import RuntimeOutput
from npc_agent.conversation.runtime.turn_state import TurnState
from npc_agent.shared.events import EventStream
from npc_agent.shared.inputs import DespawnRole
from npc_agent.shared.llm_messages import LLMRequest, LLMResponse, Message
from npc_agent.shared.response import RoleResponse
from npc_agent.shared.tool_contracts import ToolResult
from npc_agent.shared.turn import (
    CompensationNeeded,
    TurnAbortedError,
    TurnPhase,
    TurnResult,
    TurnToken,
)
from scenarios.harness import build


class OutputFailedCompensationTest(unittest.IsolatedAsyncioTestCase):
    async def test_dispatch_failure_emits_compensation(self):
        events = EventStream()
        seen: list[CompensationNeeded] = []
        events.on_event(CompensationNeeded, lambda e: seen.append(e))

        class FailingSink:
            async def dispatch(self, role_id, response, turn_id=""):
                raise RuntimeError("boom")

        gateway = OutputGateway(events=events, sink=FailingSink())
        token = TurnToken("a:1", "a", 1, 1)
        response = RoleResponse(say="你好", actions=[])
        result = TurnResult(role_id="a", response=response, executed=[], blocks=[])
        output = RuntimeOutput("a", response, token, result, epoch=1)
        executed = await gateway.dispatch(output)
        self.assertEqual(executed, [])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].kind, "output_failed")
        self.assertEqual(seen[0].role_id, "a")


class _AbortAfterToolsNode:
    """前几次检查放行，工具执行后的检查点中止（触发副作用补偿）。"""

    def __init__(self, abort_on: int = 4) -> None:
        self.turn = TurnState()
        self.turn.current_token = TurnToken("x:1", "x", 1, 0)
        self._calls = 0
        self._abort_on = abort_on

    @property
    def phase(self):
        return self.turn.phase

    @phase.setter
    def phase(self, value):
        self.turn.phase = value

    @property
    def current_token(self):
        return self.turn.current_token

    def raise_if_aborted(self) -> None:
        self._calls += 1
        if self._calls >= self._abort_on:
            raise TurnAbortedError("中止", reason="superseded", phase=self.phase)

    def raise_if_token_invalid(self, token) -> None:
        pass


class ToolSideEffectCompensationTest(unittest.IsolatedAsyncioTestCase):
    async def test_abort_after_side_effect_tool_emits_compensation(self):
        role = Role(RoleProfile(RoleCard("x", "测试", "设定")))
        provider_responses = [
            LLMResponse(
                text='{"say": null, "actions": [], "tools": [{"name": "modify", "arguments": {}}]}'
            ),
            LLMResponse(text='{"say": "完成", "actions": []}'),
        ]

        class SeqProvider:
            async def complete(self, request):
                return provider_responses.pop(0)

        async def executor(call):
            return ToolResult(call.call_id, True, {"done": True}, side_effect=True)

        events = EventStream()
        seen: list[CompensationNeeded] = []
        events.on_event(CompensationNeeded, lambda e: seen.append(e))

        with self.assertRaises(TurnAbortedError):
            await run_agent_loop(
                LLMRequest(messages=[Message("user", "改一下")]),
                SeqProvider(),
                RoleHooks(),
                events,
                role,
                _AbortAfterToolsNode(),
                tool_executor=executor,
                allow_tool=lambda name: True,
                max_tool_rounds=2,
            )
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].kind, "tool_side_effect")
        self.assertEqual(seen[0].payload["tools"], ["modify"])

    async def test_no_side_effect_no_compensation(self):
        role = Role(RoleProfile(RoleCard("x", "测试", "设定")))
        responses = [
            LLMResponse(
                text='{"say": null, "actions": [], "tools": [{"name": "look", "arguments": {}}]}'
            ),
            LLMResponse(text='{"say": "看到", "actions": []}'),
        ]

        class SeqProvider:
            async def complete(self, request):
                return responses.pop(0)

        async def executor(call):
            return ToolResult(call.call_id, True, {"view": "广场"})  # 无副作用

        events = EventStream()
        seen: list = []
        events.on_event(CompensationNeeded, lambda e: seen.append(e))
        with self.assertRaises(TurnAbortedError):
            await run_agent_loop(
                LLMRequest(messages=[]),
                SeqProvider(),
                RoleHooks(),
                events,
                role,
                _AbortAfterToolsNode(),
                tool_executor=executor,
                allow_tool=lambda name: True,
                max_tool_rounds=2,
            )
        self.assertEqual(seen, [])


class DespawnPostcommitCompensationTest(unittest.IsolatedAsyncioTestCase):
    async def test_despawn_during_dispatch_emits_compensation(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)
            seen: list[CompensationNeeded] = []
            h.events.on_event(CompensationNeeded, lambda e: seen.append(e))
            role_runtime = h.pipeline.runtime.get_role_runtime("elder")
            #  forcing 提交中状态：此时 despawn 无法取消，应发补偿事实。
            role_runtime.phase = TurnPhase.DISPATCHING
            role_runtime.current_token = TurnToken("elder:1", "elder", 1, 1)
            await h.pipeline.submit(DespawnRole("elder", "测试移除"))
            self.assertTrue(any(e.kind == "despawn_postcommit" for e in seen))


if __name__ == "__main__":
    unittest.main()