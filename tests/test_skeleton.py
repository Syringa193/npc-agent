"""骨架端到端测试：全部离线（MockProvider / 假 provider），不花钱。

运行（项目根目录）：python -m unittest tests.test_skeleton -v
"""

import asyncio
import tempfile
import unittest
from pathlib import Path

from npc_agent.conversation.context.builder import ContextBuilder
from npc_agent.conversation.context.contributors import default_contributors
from npc_agent.conversation.provider.mock import MockProvider
from npc_agent.conversation.session.manager import SessionManager
from npc_agent.conversation.session.store import JsonSessionStore
from npc_agent.conversation.types.character import CharacterCard
from npc_agent.game import TextGame
from npc_agent.outbound.dispatcher import ActionDispatcher
from npc_agent.pipeline import NpcPipeline
from npc_agent.shared.actions import Emote, Say
from npc_agent.shared.events import PlayerSpoke, StateUpdate
from npc_agent.shared.hooks import HookBus
from npc_agent.shared.messages import LLMRequest, LLMResponse
from npc_agent.shared.turn import TurnCompleted


def make_pipeline(store_dir: str, provider=None, hooks=None):
    characters = [
        CharacterCard("blacksmith", "铁锤", "铁匠", ["降级台词A"]),
        CharacterCard("elder", "橡叔", "村长", ["降级台词B"]),
    ]
    game = TextGame({c.id: c.name for c in characters})
    hooks = hooks if hooks is not None else HookBus()
    builder = ContextBuilder()
    for contributor in default_contributors("测试世界观"):
        builder.register(contributor)
    sessions = SessionManager(JsonSessionStore(Path(store_dir)))
    for character in characters:
        sessions.open(character)
    dispatcher = ActionDispatcher(game, hooks)
    pipeline = NpcPipeline(provider or MockProvider(), builder, sessions, dispatcher, hooks, game)
    return pipeline, game, sessions, hooks


class SkeletonTest(unittest.IsolatedAsyncioTestCase):
    async def test_turn_end_to_end(self):
        with tempfile.TemporaryDirectory() as d:
            pipeline, game, sessions, _ = make_pipeline(d)
            result = await pipeline.handle(PlayerSpoke("blacksmith", "你好"))
            self.assertIsNotNone(result)
            self.assertTrue(result.response.say)
            self.assertTrue(any(isinstance(a, Say) for _, a in game.received))
            self.assertEqual(sessions.get("blacksmith").turn_count, 1)
            self.assertTrue((Path(d) / "blacksmith.json").exists())

    async def test_context_order_and_prefix_stability(self):
        with tempfile.TemporaryDirectory() as d:
            pipeline, game, sessions, _ = make_pipeline(d)
            session = sessions.get("blacksmith")
            session.append_turn("旧问题", "旧回答")
            builder = ContextBuilder()
            for contributor in default_contributors("测试世界观"):
                builder.register(contributor)

            build1 = builder.build(session, PlayerSpoke("blacksmith", "新问题"), game.get_state())
            tiers = [b.tier for b in build1.blocks]
            self.assertEqual(tiers, sorted(tiers))  # 稳定在前，易变在后
            sources = [b.source for b in build1.blocks]
            self.assertGreater(sources.index("game_state"), sources.index("history"))
            self.assertEqual(build1.messages[-1].content, "新问题")  # 输入在尾部

            # 前缀稳定性：换一句输入，除尾部外逐字节不变（缓存友好的形状）
            build2 = builder.build(session, PlayerSpoke("blacksmith", "另一个问题"), game.get_state())
            self.assertEqual(build1.messages[:-1], build2.messages[:-1])

    async def test_bad_output_falls_back(self):
        class GarbageProvider:
            async def complete(self, request: LLMRequest) -> LLMResponse:
                return LLMResponse(text="我不是 JSON")

        with tempfile.TemporaryDirectory() as d:
            pipeline, game, _, _ = make_pipeline(d, provider=GarbageProvider())
            result = await pipeline.handle(PlayerSpoke("blacksmith", "你好"))
            self.assertEqual(result.response.say, "降级台词A")
            self.assertEqual(result.executed, [Say("降级台词A")])

    async def test_unknown_action_fail_closed(self):
        class EvilProvider:
            async def complete(self, request: LLMRequest) -> LLMResponse:
                return LLMResponse(text='{"say": "hi", "actions": [{"type": "summon_dragon"}]}')

        with tempfile.TemporaryDirectory() as d:
            pipeline, game, _, _ = make_pipeline(d, provider=EvilProvider())
            result = await pipeline.handle(PlayerSpoke("blacksmith", "你好"))
            # 未知动作 -> 整个响应作废走降级，危险动作绝不落地
            self.assertEqual(result.response.say, "降级台词A")
            self.assertEqual(game.received, [("blacksmith", Say("降级台词A"))])

    async def test_gate_veto_and_observer_isolation(self):
        hooks = HookBus()

        async def veto_emote(payload):
            _, action = payload
            return not isinstance(action, Emote)

        async def broken_observer(result):
            raise RuntimeError("坏观察插件")

        hooks.on_gate("before_action_dispatch", veto_emote)
        hooks.on_event(TurnCompleted, broken_observer)
        with tempfile.TemporaryDirectory() as d:
            pipeline, game, _, _ = make_pipeline(d, hooks=hooks)
            result = await pipeline.handle(PlayerSpoke("blacksmith", "你好"))
            # emote 被否决，say 照常；观察插件抛异常不影响回合
            self.assertTrue(any(isinstance(a, Say) for a in result.executed))
            self.assertFalse(any(isinstance(a, Emote) for a in result.executed))

    async def test_gate_exception_fail_closed(self):
        hooks = HookBus()

        async def broken_gate(payload):
            raise RuntimeError("闸门坏了")

        hooks.on_gate("before_action_dispatch", broken_gate)
        with tempfile.TemporaryDirectory() as d:
            pipeline, _, _, _ = make_pipeline(d, hooks=hooks)
            result = await pipeline.handle(PlayerSpoke("blacksmith", "你好"))
            self.assertEqual(result.executed, [])  # 闸门坏了就关门

    async def test_event_received_gate(self):
        hooks = HookBus()

        async def ignore_all(event):
            return False

        hooks.on_gate("event_received", ignore_all)
        with tempfile.TemporaryDirectory() as d:
            pipeline, game, sessions, _ = make_pipeline(d, hooks=hooks)
            result = await pipeline.handle(PlayerSpoke("blacksmith", "你好"))
            self.assertIsNone(result)
            self.assertEqual(sessions.get("blacksmith").turn_count, 0)
            self.assertEqual(game.received, [])

    async def test_state_update_cheap_path(self):
        class CountingProvider:
            def __init__(self):
                self.calls = 0

            async def complete(self, request: LLMRequest) -> LLMResponse:
                self.calls += 1
                return LLMResponse(text='{"say": "ok", "actions": []}')

        provider = CountingProvider()
        with tempfile.TemporaryDirectory() as d:
            pipeline, game, _, _ = make_pipeline(d, provider=provider)
            result = await pipeline.handle(StateUpdate({"time_of_day": "night"}))
            self.assertIsNone(result)
            self.assertEqual(provider.calls, 0)  # 廉价路径不调 LLM
            self.assertEqual(game.get_state()["time_of_day"], "night")

    async def test_parallel_npcs(self):
        with tempfile.TemporaryDirectory() as d:
            pipeline, _, sessions, _ = make_pipeline(d)
            results = await asyncio.gather(
                pipeline.handle(PlayerSpoke("blacksmith", "你好")),
                pipeline.handle(PlayerSpoke("elder", "你好")),
            )
            self.assertTrue(all(r is not None for r in results))
            self.assertEqual(sessions.get("blacksmith").turn_count, 1)
            self.assertEqual(sessions.get("elder").turn_count, 1)

    async def test_history_persistence_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            pipeline, _, _, _ = make_pipeline(d)
            await pipeline.handle(PlayerSpoke("blacksmith", "你好"))
            # 模拟游戏重启：同一存档目录重建管线
            _, _, sessions2, _ = make_pipeline(d)
            self.assertEqual(sessions2.get("blacksmith").turn_count, 1)


if __name__ == "__main__":
    unittest.main()