"""节点间传播：沿出边扇出话语并记录为观察。"""

import json
import tempfile
import unittest

from tests.support.harness import build as build_scenario
from conversation.types import Effect, LLMRequest, LLMResponse


class AlwaysSpeak:
    """每次返回递增台词。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回一句话。"""
        self.calls += 1
        return LLMResponse(
            text=json.dumps(
                {"say": f"话{self.calls}", "actions": []}, ensure_ascii=False
            )
        )


class PropagationTest(unittest.IsolatedAsyncioTestCase):
    """传播插件行为。"""

    async def test_speech_reaches_neighbor_as_observation(self):
        """elder 的话沿边到达 blacksmith，成为观察并可触发回应。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = AlwaysSpeak()

            def edit(channels):
                """为 elder 到 blacksmith 添加激活边。"""
                channels.add("elder", "blacksmith", can_activate=True)

            h = await build_scenario(provider, save_dir=directory, graph_edit=edit)
            await h.pipeline.perceive_role(
                "elder",
                {"text": "起个话头"},
                source_id="player",
                intent="reply",
            )
            await h.pipeline.wait_idle()
            history = h.pipeline.get_role_history("blacksmith")
            observations = [
                entry.payload.get("text")
                for entry in history
                if entry.kind == "observation"
            ]
            self.assertIn("elder对你说：话1", observations)
            self.assertGreaterEqual(provider.calls, 2)

    async def test_private_speech_hides_source(self):
        """visible=False 的 speech 渲染为匿名来源，历史 meta 不泄漏真实来源。"""
        with tempfile.TemporaryDirectory() as directory:
            def edit(channels):
                """添加一条私聊权限边。"""
                channels.add(
                    "elder",
                    "blacksmith",
                    can_activate=True,
                    visible=False,
                )

            h = await build_scenario(save_dir=directory, graph_edit=edit)
            await h.pipeline.deliver_effect(
                Effect(
                    "elder",
                    "blacksmith",
                    "speech",
                    data={"text": "秘密"},
                    activate=True,
                )
            )
            await h.pipeline.wait_idle()
            observation = next(
                message
                for message in h.pipeline.get_role_history("blacksmith")
                if message.kind == "observation"
            )
            self.assertEqual(observation.payload["text"], "有人对你说：秘密")
            self.assertIsNone(observation.source_id)

    async def test_no_edge_no_propagation(self):
        """没有出边时不传播。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = AlwaysSpeak()
            h = await build_scenario(provider, save_dir=directory)
            await h.pipeline.perceive_role(
                "elder",
                {"text": "独自说话"},
                source_id="player",
                intent="reply",
            )
            await h.pipeline.wait_idle()
            self.assertEqual(provider.calls, 1)
