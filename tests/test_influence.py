"""影响插件：权限校验、效果拒绝、可信入口（核心默认空效果注册表）。"""

import tempfile
import unittest

from scenarios.harness import build
from npc_agent.inbound import direct_event
from npc_agent.shared.internal_effect import InternalEffect
from npc_agent.shared.llm_messages import LLMRequest, LLMResponse, Message
from npc_agent.shared.turn import InternalEffectRejected


def _effect_provider(effect: dict):
    class P:
        async def complete(self, request: LLMRequest) -> LLMResponse:
            import json
            return LLMResponse(text=json.dumps(
                {"say": "嗯", "actions": [], "effects": [effect]}, ensure_ascii=False
            ))
    return P()


class InfluenceTest(unittest.IsolatedAsyncioTestCase):
    async def test_effect_not_allowed(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(
                _effect_provider({"kind": "cancel", "target": "blacksmith"}),
                save_dir=d,
                graph_edit=lambda c: c.add("elder", "blacksmith", writes=[]),
            )
            rejected = []
            h.events.on_event(InternalEffectRejected, lambda e: rejected.append(e.reason))
            await h.pipeline.submit(direct_event("elder", "你好"))
            self.assertIn("effect_not_allowed", rejected)

    async def test_rejected_no_edge(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(
                _effect_provider({"kind": "cancel", "target": "elder"}),
                save_dir=d,
            )  # blacksmith->elder 无边
            rejected = []
            h.events.on_event(InternalEffectRejected, lambda e: rejected.append(e.reason))
            await h.pipeline.submit(direct_event("blacksmith", "你好"))
            self.assertIn("no_influence_edge", rejected)

    async def test_too_many_effects(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(
                _effect_provider({"kind": "cancel", "target": "blacksmith"}),
                save_dir=d,
                graph_edit=lambda c: c.add(
                    "elder", "blacksmith", writes=["cancel"], max_effects=0
                ),
            )
            rejected = []
            h.events.on_event(InternalEffectRejected, lambda e: rejected.append(e.reason))
            await h.pipeline.submit(direct_event("elder", "你好"))
            self.assertIn("too_many_effects", rejected)

    async def test_trusted_registered_effect(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)

            def note(role, effect):
                role.history.append(Message("system", effect.text))
                return True, ""

            h.pipeline.make_api().register_effect("note", note, "笔记")
            ok = await h.pipeline.apply_internal_effect(
                InternalEffect("game", "elder", "note", text="可信事实")
            )
            self.assertTrue(ok)
            self.assertTrue(any(m.content == "可信事实" for m in h.roles.get("elder").history))

    async def test_trusted_cancel_idle_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)
            ok = await h.pipeline.apply_internal_effect(
                InternalEffect("game", "elder", "cancel")
            )
            self.assertFalse(ok)  # 空闲目标无可取消回合


if __name__ == "__main__":
    unittest.main()