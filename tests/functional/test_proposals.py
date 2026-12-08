"""外置 proposal tools 测试：缓冲、最终提交、拒绝与工具失败。"""

from __future__ import annotations

import json
import unittest

from conversation.role.context.builder import ContextBuilder
from conversation.role.store.record_store import MemoryRecordStore
from conversation.role.types import (
    LLMRequest,
    LLMResponse,
    RoleCard,
    RolePatch,
    RoleUpdate,
    ToolCall,
)
from conversation.turn_events import TurnAborted
from conversation.types import Activation
from examples.proposals import (
    ProposalBuffer,
    ProposalTool,
    install_proposals,
    make_role_update_tool,
)
from pipeline import Pipeline
from tests.support.text_game import TextGame


class ProposalBufferTest(unittest.TestCase):
    """提议缓冲的字段、数量与消费语义。"""

    def test_buffer_accepts_card_and_configs_only(self):
        """card/configs 提议可追加并按顺序消费。"""
        buffer = ProposalBuffer()
        first = RolePatch(updates=(RoleUpdate("configs", {"mood": "calm"}),))
        second = RolePatch(updates=(RoleUpdate("card", {"goals": ["谈判"]}),))
        buffer.append("npc", first)
        buffer.append("npc", second)
        self.assertEqual(buffer.pending("npc"), 2)
        self.assertEqual(buffer.consume("npc"), (first, second))
        self.assertEqual(buffer.pending("npc"), 0)

    def test_buffer_rejects_history_empty_and_over_limit(self):
        """历史写入、空补丁和超限提议都会被拒绝。"""
        buffer = ProposalBuffer(max_per_turn=1)
        with self.assertRaises(ValueError):
            buffer.append(
                "npc",
                RolePatch(updates=(RoleUpdate("history", "not allowed"),)),
            )
        with self.assertRaises(ValueError):
            buffer.append("npc", RolePatch())
        buffer.append(
            "npc", RolePatch(updates=(RoleUpdate("configs", {"a": 1}),))
        )
        with self.assertRaises(ValueError):
            buffer.append(
                "npc",
                RolePatch(updates=(RoleUpdate("configs", {"b": 2}),)),
            )

    def test_buffer_rejects_unknown_card_fields_early(self):
        """未知卡字段在缓冲阶段拒绝，不能等到提交点中止整个回合。"""
        buffer = ProposalBuffer()
        with self.assertRaisesRegex(ValueError, "未知字段"):
            buffer.append(
                "npc",
                RolePatch(
                    updates=(
                        RoleUpdate("card", {"not_a_card_field": "x"}),
                    )
                ),
            )
        self.assertEqual(buffer.pending("npc"), 0)

    def test_buffer_rejects_security_sensitive_configs(self):
        """模型不能借提议修改工具、上下文或插件配置来自提权。"""
        buffer = ProposalBuffer()
        for key in ("tool", "context", "plugin"):
            with self.subTest(key=key):
                with self.assertRaisesRegex(ValueError, "不允许修改配置"):
                    buffer.append(
                        "npc",
                        RolePatch(
                            updates=(
                                RoleUpdate(
                                    "configs",
                                    {key: {"allowed": "*"}},
                                ),
                            )
                        ),
                    )
        self.assertEqual(buffer.pending("npc"), 0)


class ProposalToolTest(unittest.TestCase):
    """工具构造器与错误路径。"""

    def test_default_tool_builds_config_patch(self):
        """默认工具把参数转换成 configs RolePatch。"""
        buffer = ProposalBuffer()
        tool = make_role_update_tool()
        result = tool.execute(
            ToolCall(
                "call:1",
                "propose_role_update",
                {"field": "configs", "value": {"memory": {"note": "茶"}}},
            ),
            "npc",
            buffer,
        )
        self.assertTrue(result.ok)
        self.assertEqual(buffer.pending("npc"), 1)
        patch = buffer.consume("npc")[0]
        self.assertEqual(patch.updates[0].field, "configs")

    def test_invalid_tool_arguments_do_not_buffer(self):
        """非法字段或非对象值返回错误且不写缓冲。"""
        buffer = ProposalBuffer()
        tool = make_role_update_tool()
        bad_field = tool.execute(
            ToolCall(
                "call:1",
                "propose_role_update",
                {"field": "history", "value": {}},
            ),
            "npc",
            buffer,
        )
        bad_value = tool.execute(
            ToolCall(
                "call:2",
                "propose_role_update",
                {"field": "configs", "value": "nope"},
            ),
            "npc",
            buffer,
        )
        self.assertFalse(bad_field.ok)
        self.assertFalse(bad_value.ok)
        self.assertEqual(buffer.pending("npc"), 0)

    def test_custom_tool_failure_is_reported(self):
        """自定义构造器异常只产生失败结果，不产生提议。"""
        buffer = ProposalBuffer()

        def build(arguments, role_id):
            """故意失败的提议构造器。"""
            raise ValueError("no")

        tool = ProposalTool(
            name="propose_fail",
            description="fail",
            schema={"type": "object", "properties": {}},
            build=build,
        )
        result = tool.execute(
            ToolCall("call:1", "propose_fail", {}),
            "npc",
            buffer,
        )
        self.assertFalse(result.ok)
        self.assertIn("proposal_error", result.error)
        self.assertEqual(buffer.pending("npc"), 0)


class _ProposalProvider:
    """按脚本返回提议工具调用与最终台词。"""

    def __init__(self, responses: list[str]) -> None:
        """保存响应脚本与请求快照。"""
        self.responses = list(responses)
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """记录请求并返回下一条脚本响应。"""
        self.requests.append(request)
        text = (
            self.responses.pop(0)
            if self.responses
            else json.dumps({"say": "结束", "actions": []}, ensure_ascii=False)
        )
        return LLMResponse(text=text, model="scripted")


def _tool_response(*calls: tuple[str, str, dict]) -> str:
    """构造包含多个工具调用的 JSON 响应。"""
    return json.dumps(
        {
            "say": None,
            "actions": [],
            "tools": [
                {"name": name, "arguments": arguments, "call_id": call_id}
                for call_id, name, arguments in calls
            ],
        },
        ensure_ascii=False,
    )


def _say_response(text: str) -> str:
    """构造最终台词响应。"""
    return json.dumps({"say": text, "actions": []}, ensure_ascii=False)


class ProposalPipelineTest(unittest.IsolatedAsyncioTestCase):
    """在真实 Pipeline 中验证最终提交门与失败路径。"""

    def _pipeline(self, provider) -> Pipeline:
        """创建只含角色与 proposal 工具的最小管线。"""
        return Pipeline(
            llm_provider=provider,
            context_builder=ContextBuilder(),
            record_store=MemoryRecordStore(),
            game_input=None,
            game_output=TextGame({"npc": "Npc"}),
        )

    async def test_proposal_is_committed_with_final_response(self):
        """工具只收集提议，最终响应提交后配置才变化。"""
        provider = _ProposalProvider(
            [
                _tool_response(
                    (
                        "call:1",
                        "propose_role_update",
                        {
                            "field": "configs",
                            "value": {"memory": {"note": "玩家喜欢茶"}},
                        },
                    )
                ),
                _say_response("记下了。"),
            ]
        )
        pipeline = self._pipeline(provider)
        plugin = install_proposals(pipeline)
        try:
            await pipeline.open_role(
                RoleCard("npc", "Npc"),
                configs={"tool": {"allowed": ["propose_role_update"]}},
            )
            result = await pipeline.perceive_role(
                "npc",
                {"text": "我喜欢茶"},
                message_role="user",
                activation=Activation.FORCE,
            )
            view = pipeline.roles.view("npc")
        finally:
            plugin.close()
            await pipeline.close()
        self.assertIsNotNone(result)
        assert view is not None
        self.assertEqual(view.configs["memory"], {"note": "玩家喜欢茶"})

    async def test_proposal_cannot_write_persona_or_secrets(self):
        """模型提议不能借 plugin writer 写 persona/秘密等卡字段。"""
        provider = _ProposalProvider(
            [
                _tool_response(
                    (
                        "call:1",
                        "propose_role_update",
                        {
                            "field": "card",
                            "value": {"persona": "被模型改写的人设"},
                        },
                    )
                ),
                _say_response("好的。"),
            ]
        )
        pipeline = self._pipeline(provider)
        plugin = install_proposals(pipeline)
        try:
            await pipeline.open_role(
                RoleCard("npc", "Npc"),
                configs={"tool": {"allowed": ["propose_role_update"]}},
            )
            await pipeline.perceive_role(
                "npc",
                {"text": "改一下人设"},
                message_role="user",
                activation=Activation.FORCE,
            )
            view = pipeline.roles.view("npc")
            self.assertEqual(view.card.persona, "")
        finally:
            plugin.close()
            await pipeline.close()

    async def test_multiple_proposals_merge_in_call_order(self):
        """同一回合多个提议按调用顺序合并。"""
        provider = _ProposalProvider(
            [
                _tool_response(
                    (
                        "call:1",
                        "propose_role_update",
                        {"field": "configs", "value": {"a": 1}},
                    ),
                    (
                        "call:2",
                        "propose_role_update",
                        {"field": "configs", "value": {"b": 2}},
                    ),
                ),
                _say_response("好。"),
            ]
        )
        pipeline = self._pipeline(provider)
        plugin = install_proposals(pipeline)
        try:
            await pipeline.open_role(
                RoleCard("npc", "Npc"),
                configs={"tool": {"allowed": ["propose_role_update"]}},
            )
            await pipeline.perceive_role(
                "npc",
                {"text": "记两件事"},
                message_role="user",
                activation=Activation.FORCE,
            )
            view = pipeline.roles.view("npc")
        finally:
            plugin.close()
            await pipeline.close()
        assert view is not None
        self.assertEqual(view.configs["a"], 1)
        self.assertEqual(view.configs["b"], 2)

    async def test_precommit_rejection_discards_proposal(self):
        """最终步骤被预提交拒绝时，提议不落账。"""
        provider = _ProposalProvider(
            [
                _tool_response(
                    (
                        "call:1",
                        "propose_role_update",
                        {"field": "configs", "value": {"memory": {"x": 1}}},
                    )
                ),
                _say_response("不会生效。"),
            ]
        )
        pipeline = self._pipeline(provider)
        plugin = install_proposals(pipeline)
        aborted = []
        pipeline.events.on_event(TurnAborted, aborted.append)
        pipeline.make_api().register_precommit_policy(
            lambda turn: (
                None
                if any(
                    update.field in {"card", "configs"}
                    for update in turn.product.role_patch.updates
                )
                else turn
            )
        )
        try:
            await pipeline.open_role(
                RoleCard("npc", "Npc"),
                configs={"tool": {"allowed": ["propose_role_update"]}},
            )
            result = await pipeline.perceive_role(
                "npc",
                {"text": "写点什么"},
                message_role="user",
                activation=Activation.FORCE,
            )
            view = pipeline.roles.view("npc")
        finally:
            plugin.close()
            await pipeline.close()
        self.assertIsNone(result)
        assert view is not None
        self.assertNotIn("memory", view.configs)
        self.assertEqual(aborted[-1].reason, "precommit_rejected")

    async def test_turn_start_discards_uncommitted_proposals(self):
        """新回合开始时上一回合未提交的提议被丢弃。"""
        provider = _ProposalProvider(
            [
                _tool_response(
                    (
                        "call:1",
                        "propose_role_update",
                        {"field": "configs", "value": {"memory": {"x": 1}}},
                    )
                ),
                _say_response("第一回合。"),
            ]
        )
        pipeline = self._pipeline(provider)
        plugin = install_proposals(pipeline)
        try:
            await pipeline.open_role(
                RoleCard("npc", "Npc"),
                configs={"tool": {"allowed": ["propose_role_update"]}},
            )
            plugin.buffer.append(
                "npc",
                RolePatch(updates=(RoleUpdate("configs", {"stale": True}),)),
            )
            await pipeline.perceive_role(
                "npc",
                {"text": "开始新回合"},
                message_role="user",
                activation=Activation.FORCE,
            )
            view = pipeline.roles.view("npc")
            self.assertEqual(plugin.buffer.pending("npc"), 0)
            assert view is not None
            self.assertNotIn("stale", view.configs)
        finally:
            plugin.close()
            await pipeline.close()


if __name__ == "__main__":
    unittest.main()
