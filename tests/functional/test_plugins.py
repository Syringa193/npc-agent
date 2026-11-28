"""插件层测试：激活、传播、权限、调度规则与插件宿主。"""


from pathlib import Path
from unittest.mock import patch
import asyncio
import json
import sys
import tempfile
import unittest

from conversation.graph import parse_permission
from conversation.effects import EffectGuardPlugin
from conversation.scheduler.causal import (
    CausalGuard,
    CausalRule,
    install_causal,
)
from conversation.scheduler.priority import AgingRule, PriorityRule
from conversation.scheduler.serial import SerialRule
from conversation.tool_registry import ToolRegistry
from conversation.scheduler import AdmissionTicket, Scheduler
from conversation.role.types import LLMRequest, LLMResponse, TurnToken
from conversation.event_stream import EventStream
from conversation.turn_events import TurnStarted
from conversation.types import (
    Activation,
    Effect,
    EffectDrop,
    EffectResult,
)
from inbound import BroadcastAdapter, EngineEvent
from pipeline.loader import PluginLoader
from tests.support.harness import build as build_scenario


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

    async def test_urgent_broadcast_replaces_running_turn(self):
        """payload.urgent 的广播在忙时顶替，而不是延迟到提交后。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = PluginCountingProvider()
            provider.gate.clear()
            h = await build_scenario(provider, save_dir=directory)
            first = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "第一句"},
                    source_id="player",
                    intent="reply",
                )
            )
            await asyncio.sleep(0.05)
            adapter = BroadcastAdapter(lambda event: ["blacksmith"])
            events = adapter.adapt(
                EngineEvent(
                    source_id="world",
                    payload={"text": "紧急变化", "urgent": True},
                    activation=Activation.AUTO,
                )
            )
            second = asyncio.create_task(h.pipeline.submit_batch(events))
            await asyncio.sleep(0.05)
            self.assertEqual(provider.calls, 2)
            provider.gate.set()
            self.assertIsNone(await first)
            self.assertIsNotNone((await second)[0])
            await h.pipeline.wait_idle()

    async def test_direct_address_bypasses_salience(self):
        """直接对话不受显著度阈值限制。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = PluginCountingProvider()
            h = await build_scenario(
                provider,
                save_dir=directory,
                activation_overrides={
                    "blacksmith": {"threshold": 1.0, "cooldown_seconds": 0}
                },
            )
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好", "salience": 0.0},
                source_id="player",
                intent="reply",
            )
            self.assertIsNotNone(result)
            self.assertEqual(provider.calls, 1)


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
    """传播插件行为。"""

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
                    activation=Activation.AUTO,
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

    async def test_directed_turn_is_private_and_released_after_delivery(self):
        """定向回合只投递给指定目标，传播落地后清理受众标记。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = PluginAlwaysSpeak()

            def edit(channels):
                """为 elder 到 blacksmith 添加激活边。"""
                channels.add("elder", "blacksmith", can_activate=True)

            h = await build_scenario(provider, save_dir=directory, graph_edit=edit)
            h.events.on_event(
                TurnStarted,
                lambda event: h.routing.direct(event.turn_id, ["blacksmith"]),
            )
            await h.pipeline.perceive_role(
                "elder",
                {"text": "只告诉你"},
                source_id="player",
                intent="reply",
            )
            await h.pipeline.wait_idle()
            observation = next(
                entry
                for entry in h.pipeline.get_role_history("blacksmith")
                if entry.kind == "observation"
            )
            self.assertEqual(observation.payload["text"], "有人对你说：话1")
            self.assertIsNone(observation.source_id)
            self.assertEqual(h.routing.snapshot()["directed_turns"], 0)

    async def test_no_edge_no_propagation(self):
        """没有出边时不传播。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = PluginAlwaysSpeak()
            h = await build_scenario(provider, save_dir=directory)
            await h.pipeline.perceive_role(
                "elder",
                {"text": "独自说话"},
                source_id="player",
                intent="reply",
            )
            await h.pipeline.wait_idle()
            self.assertEqual(provider.calls, 1)


class PermissionTest(unittest.IsolatedAsyncioTestCase):
    """模型声明 effect 的来源写权限与每回合配额。"""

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
        role_id="a",
        intent_kind="react",
        token=TurnToken(f"a:{seq}", "a", seq, 0),
        trigger=Effect("test", "a", "activate"),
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

    def test_causal_guard_rejects_cycle_and_forgets_committed(self):
        """新依赖闭合环路时被丢弃，提交后旧依赖不再占位。"""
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

    def test_causal_guard_keeps_aborted_dependency_blocking(self):
        """依赖中止后不能释放既有工作，新依赖也会被拒绝。"""
        guard = CausalGuard()
        first = Effect(
            "a",
            "b",
            "ping",
            meta={"origin_turn_id": "t1", "depends_on": ["t2"]},
        )
        guard.route(first)
        guard.abort("t2")
        self.assertEqual(guard._dependencies["t1"], {"t2"})
        later = Effect(
            "b",
            "a",
            "ping",
            meta={"origin_turn_id": "t3", "depends_on": ["t2"]},
        )
        dropped = guard.route(later)
        self.assertIsInstance(dropped, EffectDrop)
        self.assertEqual(dropped.reason, "dependency_aborted")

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

            def snapshot(self):
                """返回 inflight 快照。"""
                return {"inflight": list(self.inflight)}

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
        role_id=f"r{seq}",
        intent_kind="react",
        token=TurnToken(f"r{seq}:{seq}", f"r{seq}", seq, 0),
        trigger=Effect("test", f"r{seq}", "activate"),
        meta={"priority": priority},
        enqueued_at=enqueued_at,
    )


class PriorityTest(unittest.IsolatedAsyncioTestCase):
    """普通输入与 aging 排序。"""

    async def test_perceived_meta_reaches_scheduler(self):
        """perceive_role 的显式 meta 原样到达 AdmissionTicket。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            rule = CapturingRule()
            h.stack.api.register_scheduler_order(rule.order)
            await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好"},
                source_id="player",
                intent="reply",
                meta={"priority": 77, "depends_on": ["t0"]},
            )
            self.assertEqual(rule.tickets[-1].meta, {"priority": 77, "depends_on": ["t0"]})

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

    async def test_priority_rule_remains_stable(self):
        """固定优先级规则按优先级降序、到达顺序升序。"""
        rule = PriorityRule()
        tickets = [
            _PriorityTicket(2, 1, 0.0),
            _PriorityTicket(1, 1, 0.0),
            _PriorityTicket(3, 9, 0.0),
        ]
        self.assertEqual(
            [ticket.token.turn_id for ticket in rule.order(tickets)],
            ["r3:3", "r1:1", "r2:2"],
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
            self.assertGreaterEqual(capabilities["busy_policies"], 1)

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
