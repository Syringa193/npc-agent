"""Effect 合同：解析、注册表、路由丢弃与核心 kind。"""

import asyncio
import json
import tempfile
import unittest
from dataclasses import dataclass, replace

from tests.support.harness import build as build_scenario
from conversation.actions import ActionRegistry, DataclassActionCodec
from conversation.types import Effect, EffectRegistry, EffectResult, RoleResponse
from conversation.types import LLMRequest, LLMResponse
from conversation.role.agent.agent_loop import ResponseParseError, parse_response
from conversation.turn_events import (
    EffectApplied,
    EffectDropped,
    EffectRejected,
    TurnAborted,
)


class AlwaysSpeak:
    """固定说一句话。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回台词。"""
        return LLMResponse(
            text=json.dumps({"say": "好", "actions": []}, ensure_ascii=False)
        )


class EffectSpeak:
    """返回一条保留效果和一条应被路由丢弃的效果。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """生成不带台词的模型响应，避免触发传播。"""
        return LLMResponse(
            text=json.dumps(
                {
                    "say": None,
                    "actions": [],
                    "effects": [
                        {"kind": "ping", "target": "blacksmith", "text": "keep"},
                        {"kind": "ping", "target": "blacksmith", "text": "drop"},
                    ],
                },
                ensure_ascii=False,
            )
        )


class ThrowingEffectSpeak:
    """返回台词和一个会触发 handler 异常的效果。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """生成带危险效果的正常台词。"""
        return LLMResponse(
            text=json.dumps(
                {
                    "say": "已经提交",
                    "actions": [],
                    "effects": [
                        {"kind": "boom", "target": "blacksmith"}
                    ],
                },
                ensure_ascii=False,
            )
        )


class EffectContractTest(unittest.IsolatedAsyncioTestCase):
    """Effect 数据合同与注册表。"""

    def test_effect_has_only_control_fields_and_open_data(self):
        """Effect 不再携带 text/event 等内容快捷字段。"""
        effect = Effect(
            "game",
            "blacksmith",
            "ping",
            data={"text": "hi", "custom": 1},
        )
        self.assertEqual(effect.data["custom"], 1)
        self.assertFalse(hasattr(effect, "text"))
        self.assertFalse(hasattr(effect, "event"))

    def test_parse_response_activate_is_bool(self):
        """响应效果 activate 必须是布尔；默认 None。"""
        registry = EffectRegistry()
        registry.register(
            "speech",
            lambda node, effect: EffectResult(False),
            declarable=True,
        )
        response = parse_response(
            '{"say": "x", "actions": [], "effects": ['
            '{"kind": "speech", "target": "b", "activate": true, "text": "hi"}'
            "]}",
            effect_registry=registry,
        )
        self.assertIs(response.effects[0].activate, True)
        self.assertEqual(response.effects[0].kind, "speech")
        with self.assertRaises(ResponseParseError):
            parse_response(
                '{"say": null, "actions": [], "effects": ['
                '{"kind": "speech", "target": "b", "activate": "auto"}]}',
                effect_registry=registry,
            )

    def test_action_and_effect_codecs_own_field_shapes(self):
        """动作可解析非字符串字段，效果可使用专属 codec。"""

        @dataclass(frozen=True)
        class Stride:
            """带整数步数的测试动作。"""

            target: str
            steps: int

        class MoveCodec:
            """把 steps 解析进效果 data 的测试 codec。"""

            def parse(self, item):
                """解析移动效果。"""
                return Effect(
                    "test",
                    item["target"],
                    "move",
                    data={"steps": item["steps"]},
                )

            def schema(self):
                """返回整数 steps schema。"""
                return {
                    "type": "object",
                    "properties": {"steps": {"type": "integer"}},
                }

        actions = ActionRegistry()
        actions.register("stride", DataclassActionCodec(Stride))
        effects = EffectRegistry()
        effects.register(
            "move",
            lambda node, effect: EffectResult(False),
            declarable=True,
            codec=MoveCodec(),
        )
        response = parse_response(
            json.dumps(
                {
                    "say": None,
                    "actions": [{"type": "stride", "target": "gate", "steps": 3}],
                    "effects": [{"kind": "move", "target": "b", "steps": 2}],
                }
            ),
            effect_registry=effects,
            action_registry=actions,
        )
        self.assertEqual(response.actions[0].steps, 3)
        self.assertEqual(response.effects[0].data["steps"], 2)
        self.assertEqual(
            effects.schemas()["move"]["properties"]["steps"]["type"],
            "integer",
        )

    async def test_registry_unknown_kind_and_declarable_filter(self):
        """未知 kind 返回 None；内部 kind 默认不可被 LLM 声明。"""
        registry = EffectRegistry()
        registry.register(
            "remember",
            lambda node, effect: EffectResult(False, "ok", ("field",)),
        )
        registry.register("internal", lambda node, effect: EffectResult(False))
        result = await registry.apply(object(), Effect("a", "b", "remember"))
        self.assertEqual(result.detail, ("field",))
        self.assertIsNone(await registry.apply(object(), Effect("a", "b", "nope")))
        self.assertEqual(registry.kinds(), ("internal", "remember"))
        self.assertEqual(registry.declarable_kinds(), ())


class EffectRuntimeTest(unittest.IsolatedAsyncioTestCase):
    """核心 kind 与路由中间件。"""

    async def test_async_effect_handler_is_awaited(self):
        """异步效果处理器完成前投递不会提前返回。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AlwaysSpeak(), save_dir=directory)
            finished = []

            async def handle(node, effect):
                """异步等待后返回受理结果。"""
                await asyncio.sleep(0)
                finished.append(effect.kind)
                return EffectResult(False, "async_done")

            api = h.pipeline.make_api()
            api.register_effect("async_ping", handle)
            receipt = await h.pipeline.deliver_effect(
                Effect("game", "blacksmith", "async_ping")
            )
            self.assertTrue(receipt.accepted)
            self.assertEqual(receipt.reason, "async_done")
            self.assertEqual(finished, ["async_ping"])
            api.close()

    async def test_precommit_policy_transforms_response(self):
        """提交前策略可改写尚未写入历史的响应。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AlwaysSpeak(), save_dir=directory)

            def rewrite(turn):
                """替换模型台词。"""
                return replace(
                    turn, response=RoleResponse("提交前改写", [])
                )

            h.stack.api.register_precommit_policy(rewrite)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好"},
                source_id="player",
                intent="reply",
            )
            self.assertEqual(result.response.say, "提交前改写")
            self.assertEqual(
                h.pipeline.get_role_history("blacksmith")[-1].payload["say"],
                "提交前改写",
            )

    async def test_precommit_rejection_aborts_without_commit(self):
        """提交前拒绝不写台词，并发出回合中止事实。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AlwaysSpeak(), save_dir=directory)
            aborted = []
            h.events.on_event(TurnAborted, aborted.append)
            h.stack.api.register_precommit_policy(lambda turn: None)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好"},
                source_id="player",
                intent="reply",
            )
            self.assertIsNone(result)
            self.assertEqual(
                [
                    entry.payload.get("say")
                    for entry in h.pipeline.get_role_history("blacksmith")
                    if entry.kind == "dialogue"
                ],
                [],
            )
            self.assertEqual(aborted[-1].reason, "precommit_rejected")

    async def test_card_update_effect_applies_whitelist(self):
        """update_card 由默认插件处理；生效字段经 EffectApplied.detail 观测。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AlwaysSpeak(), save_dir=directory)
            applied = []
            h.events.on_event(EffectApplied, applied.append)
            await h.pipeline.deliver_effect(
                Effect(
                    "game",
                    "blacksmith",
                    "update_card",
                    data={"goals": ["新目标"], "id": "hijacked"},
                )
            )
            view = h.pipeline.get_role_view("blacksmith")
            self.assertEqual(view.card.goals, ("新目标",))
            self.assertEqual(view.card.id, "blacksmith")
            self.assertIn("goals", applied[-1].detail)
            self.assertNotIn("id", applied[-1].detail)

    async def test_turn_result_counts_only_applied_effects(self):
        """路由丢弃的效果进入 dropped 统计，不计入 TurnResult.effects。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(EffectSpeak(), save_dir=directory)
            api = h.pipeline.make_api()

            def handle_ping(node, effect):
                """记录已送达的 ping 效果。"""
                seen.append(effect)
                return EffectResult(False, "ok")

            seen = []

            def drop(effect):
                """丢弃指定文本的效果。"""
                return None if effect.data.get("text") == "drop" else effect

            api.register_effect("ping", handle_ping, declarable=True)
            api.register_route_middleware(drop)
            result = await h.pipeline.perceive_role(
                "blacksmith", {"text": "start"}, intent="reply"
            )
            self.assertIsNotNone(result)
            self.assertEqual(
                [effect.data["text"] for effect in result.effects], ["keep"]
            )
            self.assertEqual(result.metrics["effect_count"], 1)
            self.assertEqual(result.metrics["effect_attempted"], 2)
            self.assertEqual(result.metrics["effect_dropped"], 1)
            self.assertEqual(seen[0].meta["origin_turn_id"], result.turn_id)

    async def test_handler_failure_does_not_interrupt_committed_turn(self):
        """提交后效果 handler 异常只拒绝该效果，不阻断台词、存档与回执。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(ThrowingEffectSpeak(), save_dir=directory)
            api = h.pipeline.make_api()
            rejected = []
            h.events.on_event(EffectRejected, rejected.append)

            def explode(node, effect):
                """模拟插件效果执行失败。"""
                raise RuntimeError("boom")

            api.register_effect("boom", explode, declarable=True)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "start"},
                intent="reply",
            )
            self.assertIsNotNone(result)
            self.assertEqual(result.response.say, "已经提交")
            self.assertEqual(result.effects, [])
            self.assertEqual(result.metrics["effect_dropped"], 1)
            self.assertEqual(rejected[-1].reason, "handler_error")
            saved = h.pipeline.get_saved_role("blacksmith")
            self.assertEqual(saved.history[-1].payload, {"say": "已经提交"})
            self.assertTrue(
                any(
                    action.text == "已经提交"
                    for _, action in h.game.received
                )
            )
            api.close()

    async def test_route_middleware_failure_does_not_interrupt_turn(self):
        """路由中间件异常按带原因丢弃处理，不截断已提交回合。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(ThrowingEffectSpeak(), save_dir=directory)
            api = h.pipeline.make_api()
            dropped = []
            h.events.on_event(EffectDropped, dropped.append)

            def explode_route(effect):
                """只让模型效果经过会失败的路由策略。"""
                if effect.kind == "boom":
                    raise RuntimeError("route boom")
                return effect

            def accept(node, effect):
                """接受正常效果。"""
                return EffectResult(False, "ok")

            api.register_effect("boom", accept, declarable=True)
            api.register_route_middleware(explode_route)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "start"},
                intent="reply",
            )
            self.assertIsNotNone(result)
            self.assertEqual(result.response.say, "已经提交")
            self.assertEqual(result.metrics["effect_dropped"], 1)
            self.assertEqual(dropped[-1].reason, "route_middleware_error")
            self.assertEqual(
                h.pipeline.get_saved_role("blacksmith").history[-1].payload,
                {"say": "已经提交"},
            )
            api.close()

    async def test_unknown_effect_kind_is_rejected(self):
        """未知 kind 不执行、不发 EffectApplied，改发 EffectRejected。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AlwaysSpeak(), save_dir=directory)
            rejected = []
            h.events.on_event(EffectRejected, rejected.append)
            result = await h.pipeline.deliver_effect(
                Effect("game", "blacksmith", "nope")
            )
            self.assertFalse(result.accepted)
            self.assertEqual(result.reason, "unknown_kind")
            self.assertEqual(rejected[-1].reason, "unknown_kind")

    async def test_route_middleware_can_drop_effect(self):
        """路由中间件返回 None 丢弃效果，并发 EffectDropped。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AlwaysSpeak(), save_dir=directory)
            api = h.pipeline.make_api()

            def drop_marked(effect):
                """丢弃带 drop 标记的效果。"""
                if effect.meta.get("drop"):
                    return None
                return effect

            api.register_route_middleware(drop_marked)
            dropped = []
            h.events.on_event(EffectDropped, dropped.append)
            result = await h.pipeline.deliver_effect(
                Effect("game", "blacksmith", "activate", meta={"drop": True})
            )
            self.assertFalse(result.accepted)
            self.assertEqual(result.reason, "route_drop")
            self.assertEqual(dropped[-1].reason, "route_drop")

    async def test_cancel_role_cancels_running_turn(self):
        """cancel_role 走 cancel effect：正在跑的回合被取消。"""
        import asyncio

        class Gated:
            """阻塞到 gate 放行的 provider 替身。"""

            def __init__(self):
                """创建放行事件。"""
                self.gate = asyncio.Event()

            async def complete(self, request):
                """等待 gate 后返回一句台词。"""
                await self.gate.wait()
                return LLMResponse(text='{"say": "late", "actions": []}')

        with tempfile.TemporaryDirectory() as directory:
            provider = Gated()
            h = await build_scenario(provider, save_dir=directory)
            running = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "wait"},
                    source_id="player",
                    intent="reply",
                )
            )
            await asyncio.sleep(0.05)
            await h.pipeline.cancel_role("blacksmith")
            self.assertIsNone(await running)
            await h.pipeline.wait_idle()
