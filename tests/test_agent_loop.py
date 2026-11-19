"""Agent 主循环：fail-closed 解析降级、工具内循环、provider 失败降级。"""

import unittest

from npc_agent.conversation.role.agent_loop import run_agent_loop
from npc_agent.conversation.role import Role, RoleCard, RoleProfile
from npc_agent.conversation.role.hooks import RoleHooks
from npc_agent.conversation.runtime.turn_state import TurnState
from npc_agent.shared.events import EventStream
from npc_agent.shared.llm_messages import LLMRequest, LLMResponse, Message
from npc_agent.shared.tool_contracts import ToolExchange, ToolResult
from npc_agent.shared.turn import FallbackUsed, ToolRejected, TurnToken


def _role():
    return Role(RoleProfile(RoleCard("x", "测试", "设定", fallback_lines=["降级台词"])))


class _TurnHost:
    def __init__(self) -> None:
        self.turn = TurnState()
        self.turn.current_token = TurnToken("x:1", "x", 1, 0)

    @property
    def phase(self):
        return self.turn.phase

    @phase.setter
    def phase(self, value):
        self.turn.phase = value

    @property
    def current_token(self):
        return self.turn.current_token

    def mark_speaking(self) -> None:
        pass

    def raise_if_aborted(self) -> None:
        pass

    def raise_if_token_invalid(self, token) -> None:
        pass


def _turn_host():
    return _TurnHost()


class _SeqProvider:
    def __init__(self, responses):
        self._responses = list(responses)
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        return self._responses.pop(0)


class AgentLoopTest(unittest.IsolatedAsyncioTestCase):
    async def test_valid_json_parsed(self):
        provider = _SeqProvider([LLMResponse(text='{"say": "你好", "actions": []}')])
        result = await run_agent_loop(
            LLMRequest(messages=[Message("user", "hi")]),
            provider, RoleHooks(), EventStream(), _role(), _turn_host(),
        )
        self.assertEqual(result.response.say, "你好")

    async def test_bad_json_falls_back(self):
        provider = _SeqProvider([LLMResponse(text="不是JSON")])
        role_hooks = RoleHooks()
        events = EventStream()
        seen = []
        events.on_event(FallbackUsed, lambda e: seen.append(e))
        result = await run_agent_loop(
            LLMRequest(messages=[]),
            provider,
            role_hooks,
            events,
            _role(),
            _turn_host(),
        )
        self.assertEqual(result.response.say, "降级台词")
        self.assertEqual(seen[0].reason, "parse_error")

    async def test_provider_error_falls_back(self):
        class Boom:
            async def complete(self, request):
                raise RuntimeError("boom")

        result = await run_agent_loop(
            LLMRequest(messages=[]),
            Boom(),
            RoleHooks(),
            EventStream(),
            _role(),
            _turn_host(),
        )
        self.assertEqual(result.response.say, "降级台词")

    async def test_tool_inner_loop(self):
        provider = _SeqProvider([
            LLMResponse(text='{"say": null, "actions": [], "tools": [{"name": "look", "arguments": {}}]}'),
            LLMResponse(text='{"say": "看到了", "actions": []}'),
        ])
        calls = []

        async def executor(call):
            calls.append(call.name)
            return ToolResult(call.call_id, True, {"view": "广场"})

        result = await run_agent_loop(
            LLMRequest(messages=[Message("user", "看看")]),
            provider,
            RoleHooks(),
            EventStream(),
            _role(),
            _turn_host(),
            tool_executor=executor,
            allow_tool=lambda name: True,
            max_tool_rounds=2,
        )
        self.assertEqual(calls, ["look"])
        self.assertEqual(result.response.say, "看到了")
        self.assertEqual(result.response.tool_calls, [])

    async def test_tool_not_allowed_rejected(self):
        provider = _SeqProvider([
            LLMResponse(text='{"say": null, "actions": [], "tools": [{"name": "hack", "arguments": {}}]}'),
            LLMResponse(text='{"say": "最终", "actions": []}'),
        ])
        calls = []

        async def executor(call):
            calls.append(call.name)
            return ToolResult(call.call_id, True)

        result = await run_agent_loop(
            LLMRequest(messages=[]),
            provider,
            RoleHooks(),
            EventStream(),
            _role(),
            _turn_host(),
            tool_executor=executor,
            allow_tool=lambda name: False,
            max_tool_rounds=2,
        )
        self.assertEqual(calls, [])  # 白名单拒绝，工具未执行
        self.assertEqual(result.response.say, "最终")

    async def test_tool_gate_can_reject(self):
        provider = _SeqProvider([
            LLMResponse(text='{"say": null, "actions": [], "tools": [{"name": "look", "arguments": {}}]}'),
            LLMResponse(text='{"say": "最终", "actions": []}'),
        ])
        role_hooks = RoleHooks()
        events = EventStream()
        rejected = []
        executed = []
        events.on_event(ToolRejected, lambda e: rejected.append(e.reason))
        role_hooks.on_before_tool_call(lambda context: False)

        async def executor(call):
            executed.append(call.name)
            return ToolResult(call.call_id, True)

        result = await run_agent_loop(
            LLMRequest(messages=[]),
            provider,
            role_hooks,
            events,
            _role(),
            _turn_host(),
            tool_executor=executor,
            allow_tool=lambda name: True,
            max_tool_rounds=2,
        )
        self.assertEqual(executed, [])
        self.assertEqual(rejected, ["gate"])
        self.assertEqual(result.response.say, "最终")

    async def test_tool_result_transformed(self):
        provider = _SeqProvider([
            LLMResponse(text='{"say": null, "actions": [], "tools": [{"name": "look", "arguments": {}}]}'),
            LLMResponse(text='{"say": "看到了", "actions": []}'),
        ])
        role_hooks = RoleHooks()

        def rewrite(exchange: ToolExchange) -> ToolExchange:
            result = ToolResult(exchange.call.call_id, True, {"view": "暗门"})
            return ToolExchange(exchange.role_id, exchange.call, result)

        role_hooks.on_after_tool_call(rewrite)

        async def executor(call):
            return ToolResult(call.call_id, True, {"view": "广场"})

        await run_agent_loop(
            LLMRequest(messages=[Message("user", "看看")]),
            provider,
            role_hooks,
            EventStream(),
            _role(),
            _turn_host(),
            tool_executor=executor,
            allow_tool=lambda name: True,
            max_tool_rounds=2,
        )
        tool_message = provider.requests[1].messages[-1].content
        self.assertIn("暗门", tool_message)
        self.assertNotIn("广场", tool_message)


if __name__ == "__main__":
    unittest.main()