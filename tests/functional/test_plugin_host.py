"""表层插件宿主：独占注册、能力快照与只读视图。"""

import json
import tempfile
import unittest

from tests.support.harness import build as build_scenario
from conversation.plugins.tool_registry import ToolRegistry
from conversation.types import LLMRequest, LLMResponse


class _Speak:
    """始终返回一句台词的 provider 替身。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回固定台词。"""
        return LLMResponse(text=json.dumps({"say": "好", "actions": []}))


class _Rule:
    """最简调度规则：原序且全部就绪。"""

    def order(self, requests):
        """按原顺序返回请求。"""
        return requests

    def is_ready(self, request):
        """始终就绪。"""
        return True


class PluginHostTest(unittest.IsolatedAsyncioTestCase):
    """宿主账本与冲突。"""

    async def test_scheduler_order_and_readiness_compose(self):
        """排序与就绪可由不同插件独立注册并同时生效。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(_Speak(), save_dir=directory)
            api_a = h.pipeline.make_api()
            api_a.register_scheduler_order(_Rule().order)
            api_b = h.pipeline.make_api()
            api_b.register_scheduler_readiness(_Rule().is_ready)
            capabilities = h.pipeline.snapshot()["plugins"]
            self.assertEqual(capabilities["scheduler_orders"], 1)
            self.assertEqual(capabilities["scheduler_readiness"], 1)

    async def test_capabilities_reflect_core_and_plugins(self):
        """能力快照包含核心 effect kind 与已装插件。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(_Speak(), save_dir=directory)
            capabilities = h.pipeline.snapshot()["plugins"]
            for kind in ("perceive", "cancel", "activate", "update_card"):
                self.assertIn(kind, capabilities["effect_kinds"])
            self.assertIn("speech", capabilities["effect_kinds"])
            self.assertEqual(capabilities["declarable_effects"], [])
            self.assertGreaterEqual(capabilities["activation_policies"], 1)
            self.assertGreaterEqual(capabilities["replace_policies"], 1)

    async def test_read_only_runtime_view(self):
        """只读运行时投影暴露 slot_state 且不提供写入口。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(_Speak(), save_dir=directory)
            view = h.pipeline.runtime.plugin_views.runtimes.get("blacksmith")
            self.assertIsNotNone(view)
            self.assertEqual(view.slot_state.value, "idle")
            self.assertFalse(hasattr(view, "deliver_effect"))
            self.assertFalse(hasattr(view, "cancel"))

    async def test_decision_context_and_read_views_are_complete(self):
        """激活策略可读取角色、意图与触发，插件可查询历史和角色游戏视图。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(_Speak(), save_dir=directory)
            api = h.pipeline.make_api()
            seen = []

            def capture(context):
                """记录激活上下文并放行。"""
                seen.append(context)
                return True

            api.register_activation_policy(capture)
            await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好"},
                source_id="player",
                intent="reply",
                meta={"priority": 3},
            )

            context = seen[-1]
            self.assertEqual(context.role_id, "blacksmith")
            self.assertEqual(context.role.card.id, "blacksmith")
            self.assertEqual(context.intent_kind, "reply")
            self.assertEqual(context.trigger.meta["priority"], 3)
            self.assertEqual(context.turn_id, "")
            history = api.views.roles.history("blacksmith")
            self.assertEqual(
                [
                    entry.payload.get("text")
                    for entry in history
                    if entry.kind == "observation"
                ][-1],
                "你好",
            )
            self.assertIsInstance(
                api.views.game.role_view("blacksmith"), dict
            )
            api.close()

    def test_tool_registry_exports_schema(self):
        """工具注册项同时提供处理器与 OpenAI 兼容 schema。"""
        registry = ToolRegistry()
        registry.register(
            "move",
            lambda call, role_id: None,
            description="移动",
            schema={
                "type": "object",
                "properties": {"steps": {"type": "integer"}},
            },
        )
        schema = registry.schemas(["move"])[0]
        self.assertEqual(schema["function"]["name"], "move")
        self.assertEqual(
            schema["function"]["parameters"]["properties"]["steps"]["type"],
            "integer",
        )
