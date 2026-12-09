"""插件层测试：激活、传播、权限、调度规则与插件宿主。"""


import asyncio
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from conversation.activation import ActivationSettings
from conversation.effects import EffectGuardPlugin
from conversation.graph.edges import Edge
from conversation.graph.routing import ChannelRouting
from conversation.permissions import parse_permission
from conversation.role.agent.tools import ToolRegistry
from conversation.role.types import (
    LLMRequest,
    LLMResponse,
    Message,
    TurnToken,
)
from conversation.scheduler import Scheduler, install_causal
from conversation.scheduler.causal import CausalGuard, CausalRule
from conversation.scheduler.priority import AgingRule
from conversation.scheduler.serial import SerialRule
from conversation.turn_events import TurnAborted, TurnStarted
from conversation.types import (
    Activation,
    ActivationDecision,
    AdmissionTicket,
    Effect,
    EffectDrop,
    EffectResult,
    EventStream,
    GameView,
)
from examples.text_rules import TextRule, TextRules, install_text_rules
from inbound import BroadcastAdapter, EngineEvent
from pipeline.loader import PluginLoader
from tests.support.harness import build as build_scenario
from tests.support.roles import make_card


class PluginCountingProvider:
    """统计调用次数并返回递增台词。"""

    def __init__(self) -> None:
        """初始化调用计数与放行闸门。"""
        self.calls = 0
        self.gate = asyncio.Event()
        self.gate.set()

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """等待放行后返回一句话。"""
        self.calls += 1
        await self.gate.wait()
        return LLMResponse(text='{"say": "话", "actions": []}')


class IntakeTest(unittest.IsolatedAsyncioTestCase):
    """激活裁决的默认行为。"""

    async def test_below_threshold_records_without_turn(self):
        """低于显著度阈值：只记录观察，不调模型。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = PluginCountingProvider()
            h = await build_scenario(
                provider,
                save_dir=directory,
                activation_overrides={
                    "blacksmith": {"threshold": 0.9, "cooldown_seconds": 0}
                },
            )
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "远处传来鸟叫", "salience": 0.1},
                source_id="world",
            )
            self.assertIsNone(result)
            self.assertEqual(provider.calls, 0)
            history = h.pipeline.get_role_history("blacksmith")
            self.assertIn(
                "远处传来鸟叫",
                [entry.payload.get("text") for entry in history],
            )
            urgent = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好", "salience": 0.0},
                source_id="player",
                message_role="user",
                meta={"urgent": True},
            )
            self.assertIsNotNone(urgent)
            self.assertEqual(provider.calls, 1)

    async def test_cooldown_rejects_second_ambient_event(self):
        """冷却期内第二条环境事件不激活。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = PluginCountingProvider()
            h = await build_scenario(
                provider,
                save_dir=directory,
                activation_overrides={
                    "blacksmith": {
                        "threshold": 0.0,
                        "cooldown_seconds": 3600,
                    }
                },
            )
            first = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "第一声", "salience": 0.9},
                source_id="world",
            )
            self.assertIsNotNone(first)
            second = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "第二声", "salience": 0.9},
                source_id="world",
            )
            self.assertIsNone(second)
            self.assertEqual(provider.calls, 1)

    async def test_invalid_activation_values_fail_closed(self):
        """非法显著度与字符串 urgent 不得意外开工，非法配置回退默认值。"""
        policy = ActivationSettings.from_dict(
            {"threshold": 2.0, "cooldown_seconds": float("nan")}
        )
        self.assertEqual(policy.threshold, 1.0)
        self.assertEqual(policy.cooldown_seconds, 15.0)
        with tempfile.TemporaryDirectory() as directory:
            provider = PluginCountingProvider()
            h = await build_scenario(
                provider,
                save_dir=directory,
                activation_overrides={
                    "blacksmith": {
                        "threshold": "bad",
                        "cooldown_seconds": "bad",
                    }
                },
            )
            for salience in ("bad", None, True):
                result = await h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "invalid", "salience": salience, "urgent": "false"},
                    source_id="world",
                )
                self.assertIsNone(result)
            self.assertEqual(provider.calls, 0)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "valid", "salience": 0.9},
                source_id="world",
            )
            self.assertIsNotNone(result)
            self.assertEqual(provider.calls, 1)

    async def test_urgent_broadcast_waits_for_running_turn(self):
        """payload.urgent 的广播在忙时排队，等当前 Turn 提交后再执行。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = PluginCountingProvider()
            provider.gate.clear()
            h = await build_scenario(provider, save_dir=directory)
            first = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "第一句"},
                    source_id="player",
                    message_role="user",
                )
            )
            for _ in range(100):
                if provider.calls >= 1:
                    break
                await asyncio.sleep(0.01)
            adapter = BroadcastAdapter(lambda event: ["blacksmith"])
            events = adapter.adapt(
                EngineEvent(
                    source_id="world",
                    payload={"text": "紧急变化", "urgent": True},
                    activation=Activation.AUTO,
                )
            )
            second = asyncio.create_task(h.pipeline.submit_batch(events))
            await asyncio.sleep(0.1)
            self.assertEqual(provider.calls, 1)
            provider.gate.set()
            first_result = await first
            second_result = await second
            self.assertIsNotNone(first_result)
            self.assertIsNotNone(second_result[0])
            await h.pipeline.wait_idle()



class PluginAlwaysSpeak:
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
    """传播与通道路由行为。"""

    async def test_speech_reaches_neighbor_as_observation(self):
        """elder 的话沿边到达 blacksmith，成为观察并可触发回应。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = PluginAlwaysSpeak()

            def edit(channels):
                """为 elder 到 blacksmith 添加激活边。"""
                channels.add("elder", "blacksmith", can_activate=True)

            h = await build_scenario(provider, save_dir=directory, graph_edit=edit)
            await h.pipeline.perceive_role(
                "elder",
                {"text": "起个话头"},
                source_id="player",
                message_role="user",
            )
            await h.pipeline.wait_idle()
            history = h.pipeline.get_role_history("blacksmith")
            observations = [
                entry.payload.get("text")
                for entry in history
                if entry.kind == "speech"
            ]
            self.assertIn("你听到elder说：话1", observations)
            self.assertTrue(
                all(
                    entry.lane == "user"
                    for entry in history
                    if entry.kind == "speech"
                    and entry.relation == "observer"
                )
            )
            self.assertTrue(
                all(
                    "_graph_routed" not in entry.meta
                    for entry in history
                    if entry.kind == "speech"
                )
            )
            self.assertGreaterEqual(provider.calls, 2)


    async def test_directed_turn_is_private_and_released_after_delivery(self):
        """定向回合只投递给指定目标，传播落地后清理受众标记。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = PluginAlwaysSpeak()

            def edit(channels):
                """为 elder 到两个目标添加激活边，用于验证受众裁剪。"""
                channels.add("elder", "blacksmith", can_activate=True)
                channels.add("elder", "witness", can_activate=True)

            h = await build_scenario(provider, save_dir=directory, graph_edit=edit)
            await h.pipeline.open_role(make_card("witness"))
            h.events.on_event(
                TurnStarted,
                lambda event: h.pipeline.direct_speech(event.turn_id, ["blacksmith"]),
            )
            await h.pipeline.perceive_role(
                "elder",
                {"text": "只告诉你"},
                source_id="player",
                message_role="user",
            )
            await h.pipeline.wait_idle()
            observation = next(
                entry
                for entry in h.pipeline.get_role_history("blacksmith")
                if entry.kind == "speech"
            )
            self.assertEqual(observation.payload["text"], "有人对你说：话1")
            self.assertIsNone(observation.source_id)
            self.assertEqual(observation.turn_id, "")
            self.assertEqual(observation.event_id, "")
            self.assertNotIn("turn_id", observation.meta)
            self.assertNotIn("event_id", observation.meta)
            self.assertEqual(
                [
                    entry
                    for entry in h.pipeline.get_role_history("witness")
                    if entry.kind == "speech"
                ],
                [],
            )
            self.assertEqual(
                h.pipeline.routing_snapshot()["directed_turns"], 0
            )

    async def test_no_edge_no_propagation(self):
        """没有出边时不传播。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = PluginAlwaysSpeak()
            h = await build_scenario(provider, save_dir=directory)
            await h.pipeline.perceive_role(
                "elder",
                {"text": "独自说话"},
                source_id="player",
                message_role="user",
            )
            await h.pipeline.wait_idle()
            self.assertEqual(provider.calls, 1)


class PermissionTest(unittest.IsolatedAsyncioTestCase):
    """模型声明 effect 的来源写权限与每回合配额。"""

    def test_permission_parser_fails_closed_on_invalid_values(self):
        """字符串布尔不得授权激活或泄漏信息，非法写权限与配额按关闭处理。"""
        permission = parse_permission(
            {
                "visible": "false",
                "can_activate": "true",
                "writes": 123,
                "max_effects": "bad",
            }
        )
        self.assertFalse(permission["visible"])
        self.assertFalse(permission["can_activate"])
        self.assertEqual(permission["writes"], frozenset())
        self.assertEqual(permission["max_effects"], 0)

    async def test_edge_transform_cannot_retarget_delivery(self):
        """边 transform 只能改写信息，不能把已校验的投递改到别的目标。"""
        routing = ChannelRouting()
        effect = Effect("a", "b", "speech", data={"text": "x"})
        dropped = routing.prepare(
            Edge("a", "b", transform=lambda item: replace(item, target_id="c")),
            effect,
        )
        self.assertIsInstance(dropped, EffectDrop)
        self.assertEqual(dropped.reason, "edge_transform_retarget")

    async def test_disabled_audience_ignores_directed_markers(self):
        """audience=False 时定向标记不参与过滤或关系改写。"""
        routing = ChannelRouting(audience=False)
        routing.direct("turn:1", ["b"])
        effect = Effect(
            "a", "c", "speech", data={"text": "x"}, meta={"turn_id": "turn:1"}
        )
        prepared = routing.prepare(Edge("a", "c"), effect)
        self.assertIsInstance(prepared, Effect)
        self.assertNotIn("visible", prepared.meta)
        self.assertNotEqual(prepared.meta.get("relation"), "direct")

    async def test_first_edge_declaration_does_not_cancel_target_work(self):
        """新声明一条无激活权限的边，不得取消目标原本无关的工作。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = PluginCountingProvider()
            provider.gate.clear()
            h = await build_scenario(provider, save_dir=directory)
            aborted: list[str] = []
            h.events.on_event(
                TurnAborted, lambda event: aborted.append(event.role_id)
            )
            running = asyncio.create_task(
                h.pipeline.deliver_effect(
                    Effect(
                        "",
                        "elder",
                        "perceive",
                        data={"text": "hold"},
                        activation=Activation.FORCE,
                    )
                )
            )
            for _ in range(100):
                if provider.calls >= 1:
                    break
                await asyncio.sleep(0.01)
            await h.pipeline.update_edge("blacksmith", "elder", {})
            provider.gate.set()
            result = await asyncio.wait_for(running, 1)
            await h.pipeline.wait_idle()
            self.assertIsNotNone(result)
            self.assertNotIn("elder", aborted)

    async def test_edge_revocation_cancels_role_named_routing(self):
        """改边取消使用内部空来源，不能与名为 routing 的角色发生自目标碰撞。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = PluginCountingProvider()
            provider.gate.clear()
            h = await build_scenario(provider, save_dir=directory)
            await h.pipeline.open_role(make_card("routing"))
            await h.pipeline.update_edge(
                "elder", "routing", {"can_activate": True}
            )
            running = asyncio.create_task(
                h.pipeline.perceive_role(
                    "routing",
                    {"text": "hold"},
                    source_id="player",
                    message_role="user",
                )
            )
            for _ in range(100):
                if provider.calls >= 1:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(provider.calls, 1)
            await h.pipeline.update_edge("elder", "routing", None)
            self.assertIsNone(await asyncio.wait_for(running, timeout=1))
            provider.gate.set()
            await h.pipeline.wait_idle()

    async def test_effect_guard_checks_kind_quota_and_trusted_effects(self):
        """拒绝未授权 kind 与超配额效果；可信 effect 不经模型配额。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            api = h.pipeline.make_api()
            permissions = {
                ("elder", "blacksmith"): parse_permission(
                    {"writes": ["ping"], "max_effects": 1}
                )
            }
            EffectGuardPlugin(permissions=permissions).install(api)
            handled = []

            def handler(node, effect):
                """记录效果并接受。"""
                handled.append(effect)
                return EffectResult(False, "handled")

            api.register_effect("ping", handler, declarable=True)
            api.register_effect("boom", handler, declarable=True)

            first = await h.pipeline.deliver_effect(
                Effect(
                    "elder",
                    "blacksmith",
                    "ping",
                    meta={"origin_turn_id": "elder:1"},
                )
            )
            second = await h.pipeline.deliver_effect(
                Effect(
                    "elder",
                    "blacksmith",
                    "ping",
                    meta={"origin_turn_id": "elder:1"},
                )
            )
            denied_kind = await h.pipeline.deliver_effect(
                Effect(
                    "elder",
                    "blacksmith",
                    "boom",
                    meta={"origin_turn_id": "elder:1"},
                )
            )
            trusted = await h.pipeline.deliver_effect(
                Effect("game", "blacksmith", "ping")
            )

            self.assertTrue(first.accepted)
            self.assertFalse(second.accepted)
            self.assertEqual(second.reason, "too_many_effects")
            self.assertFalse(denied_kind.accepted)
            self.assertEqual(denied_kind.reason, "effect_not_allowed")
            self.assertTrue(trusted.accepted)
            self.assertEqual(len(handled), 2)


def _PluginTicket(seq: int, meta: dict | None = None) -> AdmissionTicket:
    """构造一条最小请求。"""
    return AdmissionTicket(
        token=TurnToken(f"a:{seq}", "a", seq, 0),
        trigger=Effect("test", "a", "perceive"),
        meta=dict(meta or {}),
    )


class CausalAndSerialRulesTest(unittest.IsolatedAsyncioTestCase):
    """就绪规则与调度器联动。"""

    async def test_causal_rule_waits_for_dependency(self):
        """依赖尚未提交时请求不被派发；提交后 wake 放行。"""
        scratch: set[str] = set()
        probe = CausalRule(scratch)
        self.assertFalse(probe.is_ready(_PluginTicket(1, {"depends_on": ["t0"]})))
        scratch.add("t0")
        self.assertTrue(probe.is_ready(_PluginTicket(1, {"depends_on": ["t0"]})))

        committed: set[str] = set()
        rule = CausalRule(committed)
        scheduler = Scheduler(EventStream(), max_concurrent_turns=1)
        scheduler.set_rule(rule)
        started: list[str] = []
        gate = asyncio.Event()

        async def executor(ticket):
            """记录启动的 turn，并等待放行。"""
            started.append(ticket.token.turn_id)
            await gate.wait()
            return None

        task = asyncio.create_task(
            scheduler.schedule(
                _PluginTicket(1, {"depends_on": ["t0"]}), executor=executor
            )
        )
        await asyncio.sleep(0.05)
        self.assertEqual(started, [])
        committed.add("t0")
        scheduler.wake()
        await asyncio.sleep(0.05)
        self.assertEqual(started, ["a:1"])
        gate.set()
        await task
        await scheduler.close()

    def test_causal_guard_tracks_cycle_commit_and_abort(self):
        """环路被拒绝，提交释放旧依赖，中止则保持既有工作持留。"""
        guard = CausalGuard()
        first = Effect(
            "a",
            "b",
            "ping",
            meta={"origin_turn_id": "t1", "depends_on": ["t2"]},
        )
        self.assertIs(guard.route(first), first)
        cycle = Effect(
            "b",
            "a",
            "ping",
            meta={"origin_turn_id": "t2", "depends_on": ["t1"]},
        )
        dropped = guard.route(cycle)
        self.assertIsInstance(dropped, EffectDrop)
        self.assertEqual(dropped.reason, "causal_cycle")
        guard.commit("t1")
        self.assertIs(guard.route(cycle), cycle)

        guard = CausalGuard()
        first = Effect(
            "a",
            "b",
            "ping",
            meta={"origin_turn_id": "t1", "depends_on": ["t2"]},
        )
        guard.route(first)
        guard.abort("t2")
        later = Effect(
            "b",
            "a",
            "ping",
            meta={"origin_turn_id": "t3", "depends_on": ["t2"]},
        )
        dropped = guard.route(later)
        self.assertIsInstance(dropped, EffectDrop)
        self.assertEqual(dropped.reason, "dependency_aborted")
        invalid = Effect("a", "b", "ping", meta={"depends_on": 123})
        dropped = guard.route(invalid)
        self.assertIsInstance(dropped, EffectDrop)
        self.assertEqual(dropped.reason, "dependency_invalid")
        self.assertFalse(
            CausalRule(set()).is_ready(
                _PluginTicket(9, {"depends_on": 123})
            )
        )

    async def test_installed_causal_rejects_cycle(self):
        """安装因果策略后，互相依赖的 Effect 在路由阶段被拒绝。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            install_causal(h.stack.api)
            first = await h.pipeline.deliver_effect(
                Effect(
                    "blacksmith",
                    "elder",
                    "perceive",
                    data={"text": "first"},
                    activation=Activation.NEVER,
                    meta={"origin_turn_id": "t1", "depends_on": ["t2"]},
                )
            )
            second = await h.pipeline.deliver_effect(
                Effect(
                    "elder",
                    "blacksmith",
                    "perceive",
                    data={"text": "cycle"},
                    activation=Activation.NEVER,
                    meta={"origin_turn_id": "t2", "depends_on": ["t1"]},
                )
            )
            self.assertTrue(first.accepted)
            self.assertFalse(second.accepted)
            self.assertEqual(second.reason, "causal_cycle")
            await h.pipeline.close()

    async def test_serial_rule_holds_while_inflight(self):
        """有在途回合时 serial 持留新请求。"""

        class View:
            """调度器快照替身。"""

            def __init__(self):
                """创建空的 inflight 列表。"""
                self.inflight = []

            @property
            def inflight_count(self):
                """返回在途数量。"""
                return len(self.inflight)

        view = View()
        rule = SerialRule(view)
        ticket = _PluginTicket(0)
        self.assertTrue(rule.is_ready(ticket))
        view.inflight = ["a:0"]
        self.assertFalse(rule.is_ready(ticket))
        view.inflight = []
        self.assertTrue(rule.is_ready(ticket))


class CapturingRule:
    """记录进入调度规则的请求。"""

    def __init__(self) -> None:
        """创建请求列表。"""
        self.tickets = []

    def order(self, tickets):
        """保持顺序并记录请求。"""
        self.tickets.extend(tickets)
        return list(tickets)

    def is_ready(self, ticket):
        """全部就绪。"""
        return True


def _PriorityTicket(seq: int, priority: int, enqueued_at: float) -> AdmissionTicket:
    """构造带优先级与入队时间的请求。"""
    return AdmissionTicket(
        token=TurnToken(f"r{seq}:{seq}", f"r{seq}", seq, 0),
        trigger=Effect("test", f"r{seq}", "perceive"),
        meta={"priority": priority},
        enqueued_at=enqueued_at,
    )


class PriorityTest(unittest.IsolatedAsyncioTestCase):
    """普通输入与 aging 排序。"""

    async def test_perceive_meta_reaches_scheduler(self):
        """perceive_role 的显式 meta 到达 AdmissionTicket，并保留 trace。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            rule = CapturingRule()
            h.stack.api.register_scheduler_order(rule.order)
            await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好"},
                source_id="player",
                message_role="user",
                meta={"priority": 77, "depends_on": ["t0"]},
            )
            meta = rule.tickets[-1].meta
            self.assertEqual(meta["priority"], 77)
            self.assertEqual(meta["depends_on"], ["t0"])
            self.assertTrue(meta["trace_id"].startswith("trace:"))

    async def test_aging_uses_each_PluginTicket_wait_and_caps_boost(self):
        """等待更久的低优先级请求可以反超，增益不超过 max_boost。"""
        rule = AgingRule(aging_seconds=30.0, max_boost=100)
        high = _PriorityTicket(1, 10, 900.0)
        low = _PriorityTicket(2, 0, 0.0)
        very_low = _PriorityTicket(3, -200, 0.0)
        with patch(
            "conversation.scheduler.priority.time.monotonic",
            return_value=390.0,
        ):
            ordered = rule.order([high, low, very_low])
        self.assertEqual(
            [ticket.token.turn_id for ticket in ordered],
            ["r2:2", "r1:1", "r3:3"],
        )

        with patch(
            "conversation.scheduler.priority.time.monotonic",
            return_value=10_000.0,
        ):
            ordered = rule.order([high, low, very_low])
        self.assertEqual(
            [ticket.token.turn_id for ticket in ordered],
            ["r1:1", "r2:2", "r3:3"],
        )



class _Speak:
    """始终返回一句台词的 provider 替身。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回固定台词。"""
        return LLMResponse(text=json.dumps({"say": "好", "actions": []}))


class _Rule:
    """最简调度规则：原序且全部就绪。"""

    def order(self, tickets):
        """按原顺序返回取餐票。"""
        return tickets

    def is_ready(self, ticket):
        """始终就绪。"""
        return True


class TextRulesTest(unittest.IsolatedAsyncioTestCase):
    """文本规则示例：input/output/prompt 三类接缝。"""

    def test_rules_apply_placements_macros_and_depth(self):
        """宏先展开，规则按 placement 与 prompt depth 生效。"""
        rules = TextRules(
            rules=(
                TextRule(
                    "name",
                    r"\bworld\b",
                    "npc",
                    placement="output",
                ),
                TextRule(
                    "prompt",
                    "secret",
                    "redacted",
                    placement="prompt",
                    depth=1,
                ),
            ),
            macros={"who": "player"},
        )
        self.assertEqual(
            rules.apply("hello {{who}} world", "output"),
            "hello player npc",
        )
        messages = [
            Message("user", "secret one"),
            Message("user", "secret two"),
        ]
        changed = rules.apply_messages(messages, "prompt")
        self.assertEqual(changed[0].content, "secret one")
        self.assertEqual(changed[1].content, "redacted two")

    async def test_plugin_wires_all_three_seams(self):
        """input 改写输入、output 在提交前改写、prompt 只改本轮请求。"""
        seen = []

        class Provider:
            """记录请求并返回固定台词。"""

            async def complete(self, request):
                """记录消息并返回一句含世界词的台词。"""
                seen.append(request)
                return LLMResponse(
                    text='{"say": "hello world", "actions": []}'
                )

        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(Provider(), save_dir=directory)
            plugin = install_text_rules(
                h.pipeline,
                TextRules(
                    rules=(
                        TextRule(
                            "input",
                            r"\bhi\b",
                            "hello",
                            placement="input",
                        ),
                        TextRule(
                            "output",
                            r"\bworld\b",
                            "npc",
                            placement="output",
                        ),
                        TextRule(
                            "prompt",
                            "private",
                            "public",
                            placement="prompt",
                        ),
                    ),
                    macros={"speaker": "blacksmith"},
                ),
            )
            effect = Effect(
                source_id="player",
                target_id="blacksmith",
                kind="perceive",
                activation=Activation.FORCE,
                data={"text": "hi private {{speaker}}"},
                message_role="user",
            )
            await h.pipeline.submit(effect)
            await asyncio.wait_for(h.pipeline.wait_idle(), timeout=2.0)
            texts = [
                entry.payload.get("text", "")
                for entry in h.pipeline.get_role_history("blacksmith")
            ]
            self.assertTrue(
                any("hello private blacksmith" in text for text in texts)
            )
            self.assertIn("hello npc", texts)
            prompt = "\n".join(
                message.content for message in seen[0].messages
            )
            self.assertIn("hello public blacksmith", prompt)
            self.assertNotIn("private blacksmith", prompt)
            plugin.close()
            self.assertFalse(plugin.installed)


class PluginHostTest(unittest.IsolatedAsyncioTestCase):
    """宿主账本与冲突。"""

    async def test_spawn_after_host_close_is_cancelled(self):
        """宿主关闭后插件观察者再派生任务只能得到已取消句柄。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(_Speak(), save_dir=directory)
            api = h.pipeline.make_api()
            await h.pipeline.close()
            spawned = api.spawn(asyncio.sleep(0))
            self.assertTrue(spawned.cancelled())
            api.close()

    async def test_api_close_restores_scheduler_and_route_registrations(self):
        """关闭插件 API 后撤销调度组件与路由中间件，调度恢复基础规则。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(_Speak(), save_dir=directory)
            api = h.pipeline.make_api()
            baseline = h.pipeline.snapshot()["plugins"]
            api.register_scheduler_order(_Rule().order)
            api.register_route_middleware(lambda effect: effect)

            capabilities = h.pipeline.snapshot()["plugins"]
            self.assertEqual(
                capabilities["scheduler_orders"], baseline["scheduler_orders"] + 1
            )
            self.assertEqual(
                capabilities["route_middlewares"],
                baseline["route_middlewares"] + 1,
            )

            api.close()
            capabilities = h.pipeline.snapshot()["plugins"]
            self.assertEqual(
                capabilities["scheduler_orders"], baseline["scheduler_orders"]
            )
            self.assertEqual(
                capabilities["route_middlewares"], baseline["route_middlewares"]
            )
            self.assertEqual(capabilities["scheduler_rule"], "FifoRule")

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
            for kind in ("perceive", "cancel", "update_card"):
                self.assertIn(kind, capabilities["effect_kinds"])
            self.assertIn("speech", capabilities["effect_kinds"])
            self.assertEqual(capabilities["declarable_effects"], [])
            self.assertGreaterEqual(capabilities["activation_policies"], 1)
            self.assertTrue(capabilities["default_activation"])
            self.assertEqual(capabilities["role_activation_overrides"], 0)
            view = h.pipeline.runtime.plugin_views.runtimes.get("blacksmith")
            self.assertIsNotNone(view)
            self.assertEqual(view.slot_state.value, "idle")
            self.assertFalse(hasattr(view, "deliver_effect"))
            self.assertFalse(hasattr(view, "cancel"))

    async def test_barrier_timeout_releases_without_cancelling(self):
        """下一轮屏障超时只放行，不取消仍在跑的 blocking 派生任务。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(_Speak(), save_dir=directory)
            api = h.pipeline.make_api()
            finished = asyncio.Event()

            async def slow():
                """超过屏障预算后才完成。"""
                await asyncio.sleep(0.1)
                finished.set()

            task = api.spawn(slow(), blocks_next_turn=True)
            released = await h.pipeline.runtime.plugins.wait_before_next_turn(
                timeout=0.02
            )
            self.assertFalse(released)
            self.assertFalse(task.done())
            await asyncio.wait_for(task, 1)
            self.assertTrue(finished.is_set())

    async def test_route_middleware_invalid_return_is_isolated(self):
        """中间件返回非 Effect 值按丢弃隔离，不冒泡到投递调用方。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(_Speak(), save_dir=directory)
            api = h.pipeline.make_api()
            api.register_route_middleware(lambda effect: {"not": "effect"})
            receipt = await h.pipeline.deliver_effect(
                Effect("", "blacksmith", "perceive", data={"text": "x"})
            )
            self.assertFalse(receipt.accepted)
            self.assertEqual(receipt.reason, "route_middleware_invalid")

    async def test_wildcard_permission_change_reaches_exact_edges(self):
        """通配权限变化立即作用于无精确条目的精确边，过期放行不泄漏。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(_Speak(), save_dir=directory)
            await h.pipeline.update_edge(
                "blacksmith", "elder", {"can_activate": True, "visible": True}
            )
            h.pipeline.set_channel_permission(
                "blacksmith", "*", {"can_activate": True, "visible": True}
            )
            h.pipeline.remove_channel_permission("blacksmith", "elder")
            h.pipeline.set_channel_permission(
                "blacksmith", "*", {"can_activate": False}
            )
            await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "灯亮了"},
                source_id="game",
                activation=Activation.FORCE,
            )
            await h.pipeline.wait_idle()
            elder_texts = [
                entry.payload.get("text", "")
                for entry in h.pipeline.get_role_history("elder")
            ]
            self.assertFalse(any("好" in text for text in elder_texts))

    async def test_set_permission_revocation_cancels_running_work(self):
        """运行期经 set_channel_permission 撤权同样触发撤票对账。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = PluginCountingProvider()
            provider.gate.clear()
            h = await build_scenario(provider, save_dir=directory)
            aborted: list[str] = []
            h.events.on_event(
                TurnAborted, lambda event: aborted.append(event.role_id)
            )
            h.pipeline.set_channel_permission(
                "blacksmith", "elder", {"can_activate": True}
            )
            task = asyncio.create_task(
                h.pipeline.deliver_effect(
                    Effect(
                        "blacksmith",
                        "elder",
                        "perceive",
                        data={"text": "干活"},
                        activation=Activation.FORCE,
                    )
                )
            )
            for _ in range(100):
                if provider.calls >= 1:
                    break
                await asyncio.sleep(0.01)
            self.assertGreaterEqual(provider.calls, 1)
            h.pipeline.set_channel_permission(
                "blacksmith", "elder", {"can_activate": False}
            )
            provider.gate.set()
            await asyncio.wait_for(task, 1)
            await h.pipeline.wait_idle()
            self.assertIn("elder", aborted)


    async def test_decision_context_and_read_views_are_complete(self):
        """激活策略可读取角色与触发，插件可查询历史和角色游戏视图。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(_Speak(), save_dir=directory)
            api = h.pipeline.make_api()
            seen = []

            def capture(context):
                """记录激活上下文并放行。"""
                seen.append(context)
                return ActivationDecision(True, reason="captured")

            api.register_activation_policy(capture)
            await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好"},
                source_id="player",
                message_role="user",
                meta={"priority": 3},
            )

            context = seen[-1]
            self.assertEqual(context.role_id, "blacksmith")
            self.assertEqual(context.role.card.id, "blacksmith")
            self.assertEqual(context.trigger.meta["priority"], 3)
            self.assertEqual(context.turn_id, "")
            history = api.views.roles.history("blacksmith")
            self.assertEqual(
                [
                    entry.payload.get("text")
                    for entry in history
                    if entry.kind == "message"
                ][-1],
                "你好",
            )
            self.assertIsInstance(
                api.views.game.role_view("blacksmith"), GameView
            )
            api.close()

    async def test_activation_policy_requires_decision(self):
        """激活策略返回 bool 等非法值时 fail-closed，观察仍先记录。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(_Speak(), save_dir=directory)
            api = h.pipeline.make_api()
            api.register_activation_policy(lambda context: True)
            with self.assertLogs(
                "conversation.activation.chain", level="ERROR"
            ):
                result = await h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "legacy bool"},
                    source_id="player",
                    activation=Activation.AUTO,
                )
            self.assertIsNone(result)
            self.assertEqual(
                [
                    entry.kind
                    for entry in h.pipeline.get_role_history("blacksmith")
                ],
                ["message"],
            )
            api.close()

    async def test_role_activation_strategy_overrides_default(self):
        """角色级策略只影响绑定角色，其他角色仍使用默认策略。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(_Speak(), save_dir=directory)
            api = h.pipeline.make_api()
            api.set_role_activation_strategy(
                "blacksmith",
                lambda context: ActivationDecision(True, reason="role_allow"),
            )

            allowed = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好", "salience": 0.0},
                source_id="player",
                activation=Activation.AUTO,
            )
            self.assertIsNotNone(allowed)
            self.assertTrue(allowed.spoke)

            blocked = await h.pipeline.perceive_role(
                "elder",
                {"text": "远处鸟叫", "salience": 0.0},
                source_id="player",
                activation=Activation.AUTO,
            )
            self.assertIsNone(blocked)

            capabilities = h.pipeline.snapshot()["plugins"]
            self.assertTrue(capabilities["default_activation"])
            self.assertEqual(capabilities["role_activation_overrides"], 1)

            api.set_role_activation_strategy("blacksmith", None)
            reset = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好", "salience": 0.0},
                source_id="player",
                activation=Activation.AUTO,
            )
            self.assertIsNone(reset)

            api.set_default_activation_strategy(
                lambda context: ActivationDecision(
                    True, reason="default_allow"
                )
            )
            default_allowed = await h.pipeline.perceive_role(
                "elder",
                {"text": "远处鸟叫", "salience": 0.0},
                source_id="player",
                activation=Activation.AUTO,
            )
            self.assertIsNotNone(default_allowed)
            api.close()

    async def test_runtime_close_cancels_plugin_background_tasks(self):
        """直接关闭 Runtime 会取消并等待插件后台任务，不遗留投递。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(_Speak(), save_dir=directory)
            api = h.pipeline.make_api()
            started = asyncio.Event()

            async def background():
                """等待外部放行的永久后台任务。"""
                started.set()
                await asyncio.Event().wait()

            task = api.spawn(background())
            await asyncio.wait_for(started.wait(), timeout=1.0)
            await h.pipeline.close()
            self.assertTrue(task.cancelled())
            api.close()

    def test_loader_routes_three_kinds_and_closes_in_reverse(self):
        """按 PLUGIN_KIND 路由三层 API，teardown 与 API 关闭都逆序。"""
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "order.txt"
            plugins = []
            for kind in ("surface", "role", "interface"):
                path = Path(directory) / f"{kind}_plugin.py"
                path.write_text(
                    "from pathlib import Path\n"
                    f"LOG = Path({str(log)!r})\n"
                    f"PLUGIN_KIND = {kind!r}\n"
                    "def setup(api):\n"
                    "    api.kind_seen = PLUGIN_KIND\n"
                    "    with LOG.open('a', encoding='utf-8') as handle:\n"
                    "        handle.write('setup ' + PLUGIN_KIND + '\\n')\n"
                    "def teardown():\n"
                    "    with LOG.open('a', encoding='utf-8') as handle:\n"
                    "        handle.write('teardown ' + PLUGIN_KIND + '\\n')\n",
                    encoding="utf-8",
                )
                plugins.append(path)

            class API:
                """记录关闭顺序的插件 API 替身。"""

                def __init__(self, kind, closes):
                    """绑定种类并初始化观测状态。"""
                    self.kind = kind
                    self.kind_seen = ""
                    self.closed = False
                    self._closes = closes

                def close(self) -> None:
                    """记录 API 已关闭。"""
                    self.closed = True
                    self._closes.append(self.kind)

            closes = []
            apis = {
                kind: API(kind, closes)
                for kind in ("surface", "role", "interface")
            }
            loader = PluginLoader(
                api_factory=lambda: apis["surface"],
                role_api_factory=lambda: apis["role"],
                interface_api_factory=lambda: apis["interface"],
            )
            self.assertEqual(loader.load_files(plugins), 3)
            self.assertEqual(
                [apis[kind].kind_seen
                 for kind in ("surface", "role", "interface")],
                ["surface", "role", "interface"],
            )
            loader.close()
            self.assertEqual(
                log.read_text(encoding="utf-8").splitlines(),
                [
                    "setup surface",
                    "setup role",
                    "setup interface",
                    "teardown interface",
                    "teardown role",
                    "teardown surface",
                ],
            )
            self.assertEqual(closes, ["interface", "role", "surface"])
            self.assertTrue(all(api.closed for api in apis.values()))

    def test_loader_registers_module_before_execution(self):
        """插件模块先进入 sys.modules，dataclass 等反射才能正常工作。"""
        with tempfile.TemporaryDirectory() as directory:
            plugin = Path(directory) / "dataclass_plugin.py"
            plugin.write_text(
                "from __future__ import annotations\n"
                "from dataclasses import dataclass\n"
                "import sys\n"
                "assert __name__ in sys.modules\n"
                "@dataclass\n"
                "class Payload:\n"
                "    value: str\n"
                "def setup(api):\n"
                "    pass\n",
                encoding="utf-8",
            )
            class API:
                """无操作插件 API。"""

                def close(self) -> None:
                    """无需清理。"""

            loader = PluginLoader(api_factory=API)
            before = set(sys.modules)
            self.assertEqual(loader.load_file(plugin), 1)
            self.assertGreater(len(set(sys.modules) - before), 0)
            loader.close()

    def test_loader_passes_optional_config_to_plugin(self):
        """插件 configure 在 setup 后接收宿主配置。"""
        with tempfile.TemporaryDirectory() as directory:
            plugin = Path(directory) / "configured_plugin.py"
            plugin.write_text(
                "CONFIG = None\n"
                "def configure(config):\n"
                "    global CONFIG\n"
                "    CONFIG = config\n"
                "    assert CONFIG == {'group': 'village'}\n"
                "def setup(api):\n"
                "    pass\n",
                encoding="utf-8",
            )

            class API:
                """无操作插件 API。"""

                def close(self) -> None:
                    """无需清理。"""

            loader = PluginLoader(api_factory=API)
            self.assertEqual(
                loader.load_file(plugin, config={"group": "village"}),
                1,
            )
            loader.close()

    def test_loader_cleans_failed_and_skipped_modules(self):
        """导入或 setup 失败时关闭独立 API，并清掉 sys.modules 残片。"""
        class API:
            """记录关闭状态的插件 API 替身。"""

            def __init__(self) -> None:
                """初始化未关闭状态。"""
                self.closed = False

            def close(self) -> None:
                """记录 API 已关闭。"""
                self.closed = True

        with tempfile.TemporaryDirectory() as directory:
            failed_import = Path(directory) / "failed_import.py"
            failed_import.write_text("raise RuntimeError('import boom')\n", encoding="utf-8")
            failed_setup = Path(directory) / "failed_setup.py"
            failed_setup.write_text(
                "def setup(api):\n    raise RuntimeError('setup boom')\n",
                encoding="utf-8",
            )
            unknown_kind = Path(directory) / "unknown_kind.py"
            unknown_kind.write_text(
                "PLUGIN_KIND = 'unknown'\ndef setup(api):\n    pass\n",
                encoding="utf-8",
            )
            for plugin in (failed_import, failed_setup, unknown_kind):
                with self.subTest(plugin=plugin.name):
                    api = API()
                    loader = PluginLoader(api_factory=lambda api=api: api)
                    before = set(sys.modules)
                    self.assertEqual(loader.load_file(plugin), 0)
                    self.assertEqual(set(sys.modules), before)
                    if plugin is failed_setup:
                        self.assertTrue(api.closed)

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


class PluginWorkTest(unittest.IsolatedAsyncioTestCase):
    """派生工作的依赖、屏障、任务组与取消元数据。"""

    async def test_dependencies_and_group_strategies(self):
        """needs 等待依赖；all_settled 收异常，fail_fast 取消兄弟任务。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(PluginCountingProvider(), save_dir=directory)
            api = h.pipeline.make_api()
            gate = asyncio.Event()
            order: list[str] = []

            async def first():
                """等待放行后记录顺序。"""
                await gate.wait()
                order.append("first")
                return "first-result"

            async def second():
                """依赖完成后记录顺序。"""
                order.append("second")
                return "second-result"

            dependency = api.spawn(first())
            follower = api.spawn(second(), needs=(dependency,))
            await asyncio.sleep(0)
            self.assertFalse(follower.done())
            gate.set()
            self.assertEqual(await dependency, "first-result")
            self.assertEqual(await follower, "second-result")
            self.assertEqual(order, ["first", "second"])

            async def boom():
                """抛出一个可观察异常。"""
                raise ValueError("boom")

            async def ok():
                """返回固定值。"""
                return 7

            settled = await api.spawn_group(
                [boom(), ok()], strategy="all_settled"
            )
            self.assertIsInstance(settled[0], ValueError)
            self.assertEqual(settled[1], 7)

            sibling_started = asyncio.Event()

            async def sibling():
                """等待被 fail_fast 取消。"""
                sibling_started.set()
                await asyncio.Event().wait()

            async def fail():
                """等兄弟启动后失败。"""
                await sibling_started.wait()
                raise RuntimeError("fail-fast")

            with self.assertRaises(RuntimeError):
                await api.spawn_group(
                    [sibling(), fail()], strategy="fail_fast"
                )
            await asyncio.sleep(0)
            statuses = {
                item["status"] for item in h.pipeline.runtime.plugins.work_snapshot()
            }
            self.assertIn("failed", statuses)
            api.close()
            await h.pipeline.close()

    async def test_blocking_work_waits_before_next_turn(self):
        """blocks_next_turn 的派生任务在 prepare 前阻塞下一次模型请求。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = PluginCountingProvider()
            h = await build_scenario(provider, save_dir=directory)
            api = h.pipeline.make_api()
            gate = asyncio.Event()

            async def settlement():
                """模拟结算工作，等待测试放行。"""
                await gate.wait()

            api.spawn(settlement(), blocks_next_turn=True)
            pending = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "开始"},
                    source_id="player",
                    message_role="user",
                )
            )
            await asyncio.sleep(0.05)
            self.assertEqual(provider.calls, 0)
            gate.set()
            result = await asyncio.wait_for(pending, timeout=2.0)
            self.assertIsNotNone(result)
            self.assertEqual(provider.calls, 1)
            api.close()
            await h.pipeline.close()

    async def test_cancel_on_event_and_background_idle(self):
        """cancel_on 在事件到达时撤销任务；background 不阻塞 wait_idle。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(PluginCountingProvider(), save_dir=directory)
            api = h.pipeline.make_api()
            started = asyncio.Event()

            async def stale():
                """等待回合完成事件撤销。"""
                started.set()
                await asyncio.Event().wait()

            task = api.spawn(stale(), cancel_on="turn_completed")
            await asyncio.wait_for(started.wait(), timeout=1.0)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "结束"},
                source_id="player",
                message_role="user",
            )
            self.assertIsNotNone(result)
            await asyncio.sleep(0.02)
            self.assertTrue(task.cancelled())

            background = api.spawn(
                asyncio.Event().wait(), background=True
            )
            await asyncio.wait_for(h.pipeline.wait_idle(), timeout=1.0)
            self.assertFalse(background.done())
            api.close()
            await h.pipeline.close()
            self.assertTrue(background.cancelled())

    async def test_registration_conflict_keeps_first_plugin(self):
        """同名注册点先注册者胜；关闭后可被下一个 API 占用。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(PluginCountingProvider(), save_dir=directory)
            first = h.pipeline.make_api()
            second = h.pipeline.make_api()
            first.register_tool("shared_tool", lambda call, role_id: None)
            second.register_tool("shared_tool", lambda call, role_id: None)
            capabilities = h.pipeline.snapshot()["plugins"]
            self.assertEqual(capabilities["registration_conflicts"], 1)
            self.assertIn(
                "shared_tool",
                h.pipeline.runtime.plugins.tool_registry.names(),
            )
            first.close()
            third = h.pipeline.make_api()
            third.register_tool("shared_tool", lambda call, role_id: None)
            self.assertIn(
                "shared_tool",
                h.pipeline.runtime.plugins.tool_registry.names(),
            )
            second.close()
            third.close()
            await h.pipeline.close()


class PluginLoaderLifecycleTest(unittest.IsolatedAsyncioTestCase):
    """manifest、启停持久化、热重载与同名冲突。"""

    class API:
        """记录关闭次数的插件 API 替身。"""

        def __init__(self) -> None:
            """初始化未关闭状态。"""
            self.closed = 0

        def close(self) -> None:
            """记录关闭次数。"""
            self.closed += 1

    def _loader(self, directory: Path, state: Path | None = None):
        """构造使用替身 API 的加载器。"""
        return PluginLoader(
            api_factory=self.API,
            state_path=state or (directory / "plugin-state.json"),
        )

    def test_manifest_disable_persists_and_enable_reloads(self):
        """禁用不 setup 且写入状态；新加载器按状态跳过，再启用可重新加载。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "lifecycle.txt"
            plugin = root / "alpha.py"
            plugin.write_text(
                "from pathlib import Path\n"
                f"LOG = Path({str(log)!r})\n"
                "PLUGIN_MANIFEST = {'name': 'alpha', 'version': '1.0', "
                "'kind': 'surface'}\n"
                "def setup(api):\n"
                "    with LOG.open('a', encoding='utf-8') as handle:\n"
                "        handle.write('setup\\n')\n"
                "def teardown():\n"
                "    with LOG.open('a', encoding='utf-8') as handle:\n"
                "        handle.write('teardown\\n')\n",
                encoding="utf-8",
            )
            state = root / "plugins.json"
            loader = self._loader(root, state)
            self.assertEqual(loader.load_file(plugin), 1)
            self.assertEqual(loader.loaded_names, ("alpha",))
            self.assertTrue(loader.set_enabled("alpha", False))
            self.assertEqual(loader.loaded_count, 0)
            self.assertIn("teardown", log.read_text(encoding="utf-8"))
            self.assertIn("alpha", state.read_text(encoding="utf-8"))
            loader.close()

            restored = self._loader(root, state)
            self.assertEqual(restored.load_file(plugin), 0)
            self.assertEqual(
                log.read_text(encoding="utf-8").count("setup"), 1
            )
            self.assertTrue(restored.set_enabled("alpha", True))
            self.assertEqual(restored.loaded_count, 1)
            self.assertEqual(
                log.read_text(encoding="utf-8").count("setup"), 2
            )
            restored.close()

    def test_manifest_compatibility_and_name_conflict(self):
        """版本不兼容跳过；同名插件先加载者胜。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            incompatible = root / "old.py"
            incompatible.write_text(
                "PLUGIN_MANIFEST = {'name': 'old', 'requires_host': '>=99.0'}\n"
                "def setup(api):\n"
                "    pass\n",
                encoding="utf-8",
            )
            first = root / "first.py"
            second = root / "second.py"
            body = (
                "PLUGIN_MANIFEST = {'name': 'same'}\n"
                "def setup(api):\n"
                "    pass\n"
            )
            first.write_text(body, encoding="utf-8")
            second.write_text(body, encoding="utf-8")
            loader = self._loader(root)
            self.assertEqual(
                loader.load_files([incompatible, first, second]), 1
            )
            self.assertEqual(loader.loaded_names, ("same",))
            loader.close()

    def test_reload_replaces_old_setup_and_module(self):
        """热重载先 teardown 旧实例，再导入并 setup 新代码。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "reload.txt"
            plugin = root / "reloadable.py"
            template = (
                "from pathlib import Path\n"
                f"LOG = Path({str(log)!r})\n"
                "PLUGIN_MANIFEST = {'name': 'reloadable'}\n"
                "def setup(api):\n"
                "    with LOG.open('a', encoding='utf-8') as handle:\n"
                "        handle.write('setup {version}\\n')\n"
                "def teardown():\n"
                "    with LOG.open('a', encoding='utf-8') as handle:\n"
                "        handle.write('teardown {version}\\n')\n"
            )
            plugin.write_text(
                template.replace("{version}", "v1"), encoding="utf-8"
            )
            loader = self._loader(root)
            self.assertEqual(loader.load_file(plugin), 1)
            plugin.write_text(
                template.replace("{version}", "v2"), encoding="utf-8"
            )
            self.assertTrue(loader.reload("reloadable"))
            self.assertEqual(loader.loaded_count, 1)
            self.assertEqual(
                log.read_text(encoding="utf-8").splitlines(),
                ["setup v1", "teardown v1", "setup v2"],
            )
            loader.close()

    def test_reload_and_reenable_keep_configure_payload(self):
        """热重载与重新启用都沿用加载时的 configure 配置。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "configure.txt"
            plugin = root / "configured.py"
            plugin.write_text(
                "from pathlib import Path\n"
                f"LOG = Path({str(log)!r})\n"
                "PLUGIN_MANIFEST = {'name': 'configured'}\n"
                "def configure(config):\n"
                "    with LOG.open('a', encoding='utf-8') as handle:\n"
                "        handle.write(f\"configure {config['tag']}\\n\")\n"
                "def setup(api):\n"
                "    pass\n",
                encoding="utf-8",
            )
            loader = self._loader(root)
            self.assertEqual(
                loader.load_file(plugin, config={"tag": "v1"}), 1
            )
            self.assertTrue(loader.reload("configured"))
            self.assertTrue(loader.set_enabled("configured", False))
            self.assertEqual(
                loader.load_file(plugin, config={"tag": "v2"}), 0
            )
            self.assertTrue(loader.set_enabled("configured", True))
            self.assertEqual(
                log.read_text(encoding="utf-8").splitlines(),
                ["configure v1", "configure v1", "configure v2"],
            )
            loader.close()

    def test_disable_unknown_plugin_is_rejected(self):
        """禁用未知插件名返回 False，不写入持久化状态。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "plugins.json"
            loader = self._loader(root, state)
            self.assertFalse(loader.set_enabled("missing", False))
            self.assertFalse(state.exists())
            loader.close()
