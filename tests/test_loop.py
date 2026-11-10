"""主循环框架测试：状态机、类型化事件流、修改点、中止。全部离线。

运行（项目根目录）：python -m unittest tests.test_loop -v
"""

import tempfile
import unittest

from npc_agent.shared.actions import Emote, MoveTo, NpcResponse, Say
from npc_agent.shared.events import PlayerSpoke
from npc_agent.shared.hooks import HookBus
from npc_agent.shared.messages import LLMRequest, LLMResponse, Message
from npc_agent.shared.turn import (
    ActionExecuted,
    ActionRejected,
    ContextBuilt,
    FallbackUsed,
    LLMResponseReceived,
    ResponseParsed,
    TurnAborted,
    TurnCompleted,
    TurnPhase,
    TurnStarted,
    TurnVetoed,
)

from tests.test_skeleton import make_pipeline

ALL_EVENTS = [
    TurnStarted,
    ContextBuilt,
    LLMResponseReceived,
    ResponseParsed,
    FallbackUsed,
    ActionExecuted,
    ActionRejected,
    TurnCompleted,
    TurnAborted,
    TurnVetoed,
]


def record_events(hooks: HookBus, session=None):
    """订阅全部事件，返回 (事件列表, 事件发生时的 phase 列表)。"""
    events = []
    phases = []

    def make_handler(cls):
        async def handler(event):
            events.append(event)
            if session is not None:
                phases.append(session.phase)

        return handler

    for cls in ALL_EVENTS:
        hooks.on_event(cls, make_handler(cls))
    return events, phases


class ScriptedProvider:
    """固定输出的 provider，记录收到的请求。"""

    def __init__(self, text: str):
        self.text = text
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        return LLMResponse(text=self.text)


class LoopTest(unittest.IsolatedAsyncioTestCase):
    async def test_event_sequence_and_phase_transitions(self):
        hooks = HookBus()
        with tempfile.TemporaryDirectory() as d:
            pipeline, _, sessions, _ = make_pipeline(d, hooks=hooks)
            session = sessions.get("blacksmith")
            events, phases = record_events(hooks, session)
            await pipeline.handle(PlayerSpoke("blacksmith", "你好"))

            self.assertEqual(
                [type(e) for e in events],
                [
                    TurnStarted,
                    ContextBuilt,
                    LLMResponseReceived,
                    ResponseParsed,
                    ActionExecuted,  # Say
                    ActionExecuted,  # Emote(wave)
                    TurnCompleted,
                ],
            )
            self.assertEqual(
                phases,
                [
                    TurnPhase.BUILDING_CONTEXT,
                    TurnPhase.BUILDING_CONTEXT,
                    TurnPhase.REQUESTING_LLM,
                    TurnPhase.PARSING,
                    TurnPhase.DISPATCHING,
                    TurnPhase.DISPATCHING,
                    TurnPhase.COMPLETED,
                ],
            )
            self.assertEqual(session.phase, TurnPhase.COMPLETED)
            self.assertIsInstance(events[-1].result.executed[0], Say)

    async def test_before_parse_strips_code_fence(self):
        hooks = HookBus()

        async def strip_fence(raw: str):
            text = raw.strip()
            if text.startswith("```"):
                return text.split("\n", 1)[-1].rstrip()[:-3]
            return None

        hooks.on_transform("before_parse", strip_fence)
        provider = ScriptedProvider('```json\n{"say": "你好", "actions": []}\n```')
        with tempfile.TemporaryDirectory() as d:
            pipeline, game, sessions, _ = make_pipeline(d, provider=provider, hooks=hooks)
            result = await pipeline.handle(PlayerSpoke("blacksmith", "你好"))
            self.assertEqual(result.response.say, "你好")
            self.assertEqual(sessions.get("blacksmith").history[-1].content, "你好")

    async def test_after_parse_modifies_final_response(self):
        hooks = HookBus()

        async def censor(response: NpcResponse):
            if response.say and "笨蛋" in response.say:
                return NpcResponse(say=response.say.replace("笨蛋", "***"), actions=response.actions)
            return None

        hooks.on_transform("after_parse", censor)
        provider = ScriptedProvider('{"say": "你这个笨蛋", "actions": []}')
        with tempfile.TemporaryDirectory() as d:
            pipeline, game, sessions, _ = make_pipeline(d, provider=provider, hooks=hooks)
            result = await pipeline.handle(PlayerSpoke("blacksmith", "你好"))
            self.assertEqual(result.response.say, "你这个***")
            self.assertEqual(game.received, [("blacksmith", Say("你这个***"))])
            # 历史存的是转换后的最终文本
            self.assertEqual(sessions.get("blacksmith").history[-1].content, "你这个***")

    async def test_after_context_build_modifies_messages(self):
        hooks = HookBus()

        async def inject(build):
            build.messages.insert(-1, Message("system", "注入的额外知识"))
            return build

        hooks.on_transform("after_context_build", inject)
        provider = ScriptedProvider('{"say": "ok", "actions": []}')
        with tempfile.TemporaryDirectory() as d:
            pipeline, _, _, _ = make_pipeline(d, provider=provider, hooks=hooks)
            await pipeline.handle(PlayerSpoke("blacksmith", "你好"))
            sent = provider.requests[0].messages
            self.assertEqual(sent[-2].content, "注入的额外知识")
            self.assertEqual(sent[-1].content, "你好")  # 玩家输入仍在尾部

    async def test_abort_before_turn(self):
        hooks = HookBus()
        with tempfile.TemporaryDirectory() as d:
            pipeline, game, sessions, _ = make_pipeline(d, hooks=hooks)
            session = sessions.get("blacksmith")
            events, _ = record_events(hooks)
            session.abort()
            result = await pipeline.handle(PlayerSpoke("blacksmith", "你好"))
            self.assertIsNone(result)
            self.assertEqual(session.phase, TurnPhase.ABORTED)
            self.assertEqual(session.turn_count, 0)
            self.assertEqual(game.received, [])
            aborted = [e for e in events if isinstance(e, TurnAborted)]
            self.assertEqual(len(aborted), 1)
            self.assertEqual(aborted[0].phase, TurnPhase.BUILDING_CONTEXT)

    async def test_abort_mid_turn_skips_llm(self):
        hooks = HookBus()
        provider = ScriptedProvider('{"say": "ok", "actions": []}')
        with tempfile.TemporaryDirectory() as d:
            pipeline, game, sessions, _ = make_pipeline(d, provider=provider, hooks=hooks)
            session = sessions.get("blacksmith")
            aborted_once = False

            async def abort_on_context(event):
                nonlocal aborted_once
                if not aborted_once:
                    aborted_once = True
                    session.abort()

            hooks.on_event(ContextBuilt, abort_on_context)
            events, _ = record_events(hooks)
            result = await pipeline.handle(PlayerSpoke("blacksmith", "你好"))
            self.assertIsNone(result)
            self.assertEqual(provider.requests, [])  # 阶段边界检查，LLM 没被调用
            self.assertEqual(session.phase, TurnPhase.ABORTED)
            self.assertEqual(game.received, [])
            self.assertTrue(any(isinstance(e, TurnAborted) for e in events))
            # 中止标志不残留：下一回合正常
            result = await pipeline.handle(PlayerSpoke("blacksmith", "你好"))
            self.assertIsNotNone(result)
            self.assertEqual(session.phase, TurnPhase.COMPLETED)

    async def test_fallback_emits_event_and_completes(self):
        hooks = HookBus()
        provider = ScriptedProvider("我不是 JSON")
        with tempfile.TemporaryDirectory() as d:
            pipeline, _, sessions, _ = make_pipeline(d, provider=provider, hooks=hooks)
            events, _ = record_events(hooks)
            result = await pipeline.handle(PlayerSpoke("blacksmith", "你好"))
            self.assertEqual(result.response.say, "降级台词A")
            fallbacks = [e for e in events if isinstance(e, FallbackUsed)]
            self.assertEqual(len(fallbacks), 1)
            self.assertEqual(fallbacks[0].reason, "parse_error")
            self.assertTrue(any(isinstance(e, TurnCompleted) for e in events))
            self.assertEqual(sessions.get("blacksmith").phase, TurnPhase.COMPLETED)

    async def test_veto_emits_event(self):
        hooks = HookBus()

        async def ignore_all(event):
            return False

        hooks.on_gate("event_received", ignore_all)
        with tempfile.TemporaryDirectory() as d:
            pipeline, _, sessions, _ = make_pipeline(d, hooks=hooks)
            events, _ = record_events(hooks)
            result = await pipeline.handle(PlayerSpoke("blacksmith", "你好"))
            self.assertIsNone(result)
            self.assertEqual(sessions.get("blacksmith").phase, TurnPhase.VETOED)
            self.assertTrue(any(isinstance(e, TurnVetoed) for e in events))
            self.assertFalse(any(isinstance(e, TurnStarted) for e in events))

    async def test_action_rejected_events_gate_and_game(self):
        hooks = HookBus()

        async def veto_emote(payload):
            _, action = payload
            return not isinstance(action, Emote)

        hooks.on_gate("before_action_dispatch", veto_emote)
        provider = ScriptedProvider(
            '{"say": "hi", "actions": [{"type": "emote", "name": "wave"},'
            ' {"type": "move_to", "target": "nowhere"}]}'
        )
        with tempfile.TemporaryDirectory() as d:
            pipeline, _, _, _ = make_pipeline(d, provider=provider, hooks=hooks)
            events, _ = record_events(hooks)
            await pipeline.handle(PlayerSpoke("blacksmith", "你好"))
            rejected = [e for e in events if isinstance(e, ActionRejected)]
            self.assertEqual({e.by for e in rejected}, {"gate", "game"})
            by_type = {type(e.action): e.by for e in rejected}
            self.assertEqual(by_type[Emote], "gate")
            self.assertEqual(by_type[MoveTo], "game")


if __name__ == "__main__":
    unittest.main()