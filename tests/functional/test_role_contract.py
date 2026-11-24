"""角色跨层读取合同：视图是独立快照，历史只通过查询函数读取。"""

import json
import tempfile
import unittest
from pathlib import Path

from conversation.actions import default_action_registry
from conversation.events import EventStream
from conversation.plugins.tool_registry import ToolRegistry
from conversation.role import Role, RoleCard, RoleProfile
from conversation.role.agent.role_agent import RoleAgent
from conversation.role.context.builder import ContextBuilder
from conversation.role.hooks import RoleHooks
from conversation.types import (
    HistoryEntry,
    LLMRequest,
    LLMResponse,
    RoleResponse,
    ToolCall,
    ToolResult,
    TurnPhase,
    TurnToken,
)
from tests.support.assets import load_role_cards
from tests.support.harness import build as build_scenario


class RoleViewContractTest(unittest.TestCase):
    """角色跨层只读合同。"""

    def setUp(self) -> None:
        """准备一个带配置与秘密的角色。"""
        card = RoleCard(
            "x",
            "测试",
            "设定",
            goals=["旧目标"],
            secrets=["秘密"],
            fallback_lines=["……"],
            plugin_config={"mode": "old", "nested": {"value": 0}},
        )
        self.role = Role(RoleProfile(card))

    def test_view_is_an_independent_snapshot(self):
        """视图是深拷贝快照，修改它不影响活角色。"""
        view = self.role.view()
        self.assertIsNot(view.card, self.role.card)
        self.assertEqual(view.card.goals, ("旧目标",))
        self.assertFalse(hasattr(view, "goals"))
        self.assertFalse(hasattr(view, "start_mode"))
        self.assertFalse(hasattr(view, "last_active_at"))

        view.card.plugin_config["mode"] = "mutated-in-view"
        view.card.plugin_config["nested"]["value"] = 2
        self.assertEqual(self.role.card.plugin_config["mode"], "old")
        self.assertEqual(self.role.card.plugin_config["nested"]["value"], 0)

        self.role.append_entry(
            HistoryEntry("dialogue", {"say": "回答"}, source_id="x")
        )
        self.role.update_card({"goals": ["新目标"]})

        self.assertEqual(self.role.turn_count, 1)
        self.assertEqual(view.card.goals, ("旧目标",))

    def test_open_card_data_can_be_updated(self):
        """角色卡的开放 data 可合并更新，未知顶层字段仍忽略。"""
        self.role.update_card(
            {
                "data": {"custom": {"value": 2}, "new_field": True},
                "unknown": "ignored",
            }
        )
        self.assertEqual(self.role.card.data["custom"], {"value": 2})
        self.assertTrue(self.role.card.data["new_field"])
        self.assertNotIn("unknown", self.role.card.data)

    def test_role_card_loader_preserves_explicit_data(self):
        """内容加载器合并显式 data 与未知顶层字段，不重复包裹 data。"""
        with tempfile.TemporaryDirectory() as directory:
            roles = Path(directory) / "roles"
            roles.mkdir()
            (roles / "x.json").write_text(
                json.dumps(
                    {
                        "id": "x",
                        "name": "测试",
                        "persona": "设定",
                        "data": {"explicit": 1, "shared": "explicit"},
                        "custom": 2,
                        "shared": "top",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            card = load_role_cards(Path(directory))[0]
        self.assertEqual(
            card.data,
            {"explicit": 1, "custom": 2, "shared": "explicit"},
        )

    def test_history_snapshot_is_a_tuple(self):
        """历史快照是不可变 tuple，并支持 limit。"""
        self.role.append_exchange("问", "答")
        snapshot = self.role.history_snapshot()
        self.assertIsInstance(snapshot, tuple)
        self.assertEqual(
            [entry.payload.get("text") or entry.payload.get("say") for entry in snapshot],
            ["问", "答"],
        )
        self.assertEqual(len(self.role.history_snapshot(1)), 1)

    def test_update_card_refreshes_profile_policies(self):
        """卡补丁只应用已知字段并刷新 profile 策略。"""
        applied = self.role.update_card(
            {
                "context_config": {"history_window": 3},
                "tool_config": {"allowed": ["look"]},
                "unknown": "ignored",
            }
        )
        self.assertEqual(applied, ("context_config", "tool_config"))
        self.assertEqual(self.role.profile.context.options["history_window"], 3)
        self.assertTrue(self.role.profile.tools.allows("look"))
        self.assertIs(self.role.card, self.role.profile.card)
        self.assertEqual(self.role.card.context_config["history_window"], 3)


class RoleHookContextTest(unittest.IsolatedAsyncioTestCase):
    """角色钩子收到显式回合身份。"""

    async def test_hook_context_identifies_role_and_turn(self):
        """全局钩子可区分并发角色与回合。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            seen = []

            def capture(context, build):
                """记录上下文并保持原组装结果。"""
                seen.append(context)
                return None

            h.stack.role_api.on_after_context_build(capture)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好"},
                source_id="player",
                intent="reply",
            )
            self.assertIsNotNone(result)
            context = seen[-1]
            self.assertEqual(context.role_id, "blacksmith")
            self.assertEqual(context.turn_id, result.turn_id)
            self.assertEqual(context.intent_kind, "reply")

    async def test_all_role_hooks_run_through_public_pipeline(self):
        """LLM、parse 与 tool 钩子通过公共 Pipeline 路径端到端执行。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(
                _ToolProvider("look"), save_dir=directory
            )
            seen = []
            contexts = []

            def capture(name):
                """生成记录钩子调用的回调。"""
                def callback(context, payload):
                    """记录钩子与回合身份并保持原载荷。"""
                    seen.append(name)
                    contexts.append(context)
                    return payload
                return callback

            def allow_tool(context, call_context):
                """放行工具并记录调用。"""
                seen.append("before_tool")
                contexts.append(context)
                return True

            def rewrite_response(context, response):
                """改写最终台词并记录钩子。"""
                seen.append("after_parse")
                contexts.append(context)
                return RoleResponse(
                    "hooked",
                    response.actions,
                    response.effects,
                    response.tool_calls,
                )

            h.stack.role_api.on_before_llm_request(capture("before_llm"))
            h.stack.role_api.on_before_parse(capture("before_parse"))
            h.stack.role_api.on_after_parse(rewrite_response)
            h.stack.role_api.on_before_tool_call(allow_tool)
            h.stack.role_api.on_after_tool_call(capture("after_tool"))
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "看看"},
                intent="reply",
            )
            self.assertIsNotNone(result)
            self.assertEqual(result.response.say, "hooked")
            self.assertIn("before_llm", seen)
            self.assertIn("before_parse", seen)
            self.assertIn("after_parse", seen)
            self.assertIn("before_tool", seen)
            self.assertIn("after_tool", seen)
            self.assertTrue(
                all(context.role_id == "blacksmith" for context in contexts)
            )
            self.assertTrue(
                all(context.turn_id == result.turn_id for context in contexts)
            )


class _ToolProvider:
    """先请求工具，再返回最终台词的 provider。"""

    def __init__(self, tool_name: str = "ping") -> None:
        """保存两次模型请求与首轮工具名。"""
        self.requests: list[LLMRequest] = []
        self.tool_name = tool_name

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """第一轮返回原生工具调用，第二轮返回台词。"""
        self.requests.append(request)
        if len(self.requests) == 1:
            return LLMResponse(
                text="",
                tool_calls=[ToolCall("call:1", self.tool_name, {})],
            )
        return LLMResponse(text='{"say": "done", "actions": []}')


class _TurnHost:
    """RoleAgent 需要的最小回合宿主。"""

    def __init__(self, token: TurnToken) -> None:
        """保存当前令牌与相位。"""
        self.current_token = token
        self.phase = TurnPhase.IDLE

    def advance_phase(self, phase: TurnPhase) -> None:
        """更新观测相位。"""
        self.phase = phase

    def raise_if_aborted(self) -> None:
        """测试宿主不中止。"""
        return None

    def raise_if_token_invalid(self, token: TurnToken) -> None:
        """测试宿主不淘汰令牌。"""
        return None


class ToolSchemaIntegrationTest(unittest.IsolatedAsyncioTestCase):
    """工具 schema 进入模型请求并跨工具循环保留。"""

    async def test_tool_schema_survives_agent_loop(self):
        """两轮模型请求都携带已注册工具 schema。"""
        async def ping(call: ToolCall, role_id: str) -> ToolResult:
            """返回工具成功结果。"""
            return ToolResult(call.call_id, True, "pong")

        tools = ToolRegistry()
        tools.register(
            "ping",
            ping,
            schema={
                "type": "object",
                "properties": {},
            },
        )
        provider = _ToolProvider()
        card = RoleCard(
            "x",
            "测试",
            "设定",
            tool_config={"allowed": ["ping"]},
        )
        role = Role(RoleProfile.from_card(card))
        role.actions = default_action_registry()
        agent = RoleAgent(
            context_builder=ContextBuilder(),
            llm_provider=provider,
            role_hooks=RoleHooks(),
            events=EventStream(),
            role_view_provider=lambda role_id: {},
            tool_gateway=tools,
            tool_schema_provider=tools,
        )
        token = TurnToken("x:1", "x", 1, 0)
        outcome = await agent.run(
            role, "react", {"text": "go"}, token, _TurnHost(token)
        )
        self.assertEqual(outcome.response.say, "done")
        self.assertEqual(len(provider.requests), 2)
        for request in provider.requests:
            self.assertEqual(request.tools[0]["function"]["name"], "ping")


if __name__ == "__main__":
    unittest.main()
