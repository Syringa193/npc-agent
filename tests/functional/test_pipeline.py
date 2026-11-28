"""Pipeline 与 GameSession 测试：预设、边界、门面生命周期及动作回执。"""


from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from conversation.actions import Say
from conversation.actions import Emote
from conversation.role.context.builder import ContextBuilder
from conversation.role.context.sources import dialogue_sources
from conversation.role.provider.mock import MockProvider
from conversation.role.store.json_store import JsonRoleStore
from conversation.runtime import SingleRuntime
from conversation.turn_events import (
    ActionExecuted,
    ActionRejected,
    EventDropped,
    RoleOpened,
)
from conversation.role.types import (
    LLMRequest,
    LLMResponse,
    REPLY,
)
from conversation.event_stream import EventStream
from conversation.types import (
    Activation,
    Effect,
    GameResponse,
    InboundDrop,
    StateUpdate,
)
from inbound import BroadcastAdapter, EngineEvent, direct_event, group_resolver
from outbound import ActionDispatcher
from pipeline import GameSession, Pipeline, build_game_session, install_preset
from tests.support.game_adapters import HeadlessGameAdapter
from tests.support.harness import build as build_scenario
from tests.support.roles import make_card

from interfaces import ActionContext, BoundaryHooks


class CountingProvider:
    """统计模型调用次数。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回一句固定台词。"""
        self.calls += 1
        return LLMResponse(text='{"say": "话", "actions": []}')


class BoundaryTest(unittest.IsolatedAsyncioTestCase):
    """入站 boundary 与 runtime 的接线。"""

    async def test_rejected_event_never_enters_conversation(self):
        """gate 拒绝后不记录观察、不调 provider，并发出丢弃事实。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingProvider()
            h = await build_scenario(provider, save_dir=directory)
            seen = []
            dropped = []
            api = h.pipeline.interface_api()
            api.on_event_received(lambda event: seen.append(event) or False)
            h.events.on_event(EventDropped, dropped.append)

            result = await h.pipeline.submit(
                direct_event(
                    "blacksmith", {"text": "不该进入"}, source_id="player"
                )
            )

            self.assertIsNone(result)
            self.assertEqual(len(seen), 1)
            self.assertEqual(provider.calls, 0)
            self.assertEqual(h.pipeline.get_role_history("blacksmith"), ())
            self.assertEqual([event.reason for event in dropped], ["inbound_gate_rejected"])
            api.close()

    async def test_middleware_transforms_and_drops_all_signals(self):
        """输入中间件可变换感知与状态信号，也可带原因丢弃。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingProvider()
            h = await build_scenario(provider, save_dir=directory)
            dropped = []
            h.events.on_event(EventDropped, dropped.append)
            api = h.pipeline.interface_api()

            def middleware(event):
                """变换两种内置信号，并丢弃指定文本。"""
                if isinstance(event, StateUpdate):
                    return StateUpdate({"rewritten": True})
                if event.payload.get("text") == "drop":
                    return InboundDrop(event, "blocked_by_middleware")
                return replace(
                    event,
                    payload={**event.payload, "text": "rewritten"},
                )

            api.on_inbound_middleware(middleware)
            await h.pipeline.submit(StateUpdate({"original": True}))
            self.assertTrue(h.game.get_world_state()["rewritten"])
            await h.pipeline.submit(
                direct_event(
                    "blacksmith", {"text": "hello"}, source_id="player"
                )
            )
            await h.pipeline.submit(
                direct_event(
                    "blacksmith", {"text": "drop"}, source_id="player"
                )
            )

            history = h.pipeline.get_role_history("blacksmith")
            self.assertEqual(
                [
                    entry.payload.get("text")
                    for entry in history
                    if entry.kind == "observation"
                ],
                ["rewritten"],
            )
            self.assertEqual(provider.calls, 1)
            self.assertEqual(
                [event.reason for event in dropped],
                ["blocked_by_middleware"],
            )
            api.close()

    async def test_gate_covers_state_update(self):
        """边界闸门同样可以拒绝廉价状态更新。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingProvider(), save_dir=directory)
            api = h.pipeline.interface_api()
            api.on_event_received(lambda event: False)
            await h.pipeline.submit(StateUpdate({"blocked": True}))
            self.assertNotIn("blocked", h.game.get_world_state())
            api.close()

    async def test_non_bool_and_raising_gates_fail_closed(self):
        """None、0、非 bool 与异常都不能被当成放行。"""
        for value in (None, 0, "yes"):
            with self.subTest(value=value):
                hooks = BoundaryHooks()
                hooks.on_event_received(lambda event, result=value: result)
                self.assertFalse(await hooks.event_received(object()))
                hooks.on_before_action_dispatch(
                    lambda context, result=value: result
                )
                self.assertFalse(
                    await hooks.before_action_dispatch(
                        ActionContext("npc", Say("hello"))
                    )
                )

        def explode(event):
            """模拟边界插件故障。"""
            raise RuntimeError("gate boom")

        hooks = BoundaryHooks()
        hooks.on_event_received(explode)
        self.assertFalse(await hooks.event_received(object()))


class _Game:
    """最小游戏端口替身。"""

    def get_world_state(self):
        """返回空世界状态。"""
        return {}

    def get_role_view(self, role_id):
        """返回空角色视图。"""
        return {}

    def apply_state_update(self, updates):
        """忽略廉价状态更新。"""
        return None

    async def dispatch(self, role_id, response, turn_id=""):
        """不交付任何动作。"""
        return []


class DefaultsTest(unittest.IsolatedAsyncioTestCase):
    """预设档位与逐项开关。"""

    async def test_standard_components(self):
        """standard：actions/card_updates/activation/propagation/audience/memory。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(None, save_dir=directory)
            self.assertEqual(
                h.stack.components,
                (
                    "actions",
                    "card_updates",
                    "activation",
                    "propagation",
                    "audience",
                    "memory",
                ),
            )

    async def test_full_requires_explicit_permissions(self):
        """full 不再从活角色隐式推导权限。"""
        with tempfile.TemporaryDirectory() as directory:
            builder = ContextBuilder()
            for contributor in dialogue_sources("世界"):
                builder.register(contributor)
            game = _Game()
            pipeline = Pipeline(
                llm_provider=None,
                context_builder=builder,
                role_store=JsonRoleStore(Path(directory)),
                game_input=game,
                game_output=game,
            )
            from pipeline import install_preset

            with self.assertRaises(ValueError):
                install_preset(pipeline, preset="full")
            stack = install_preset(
                pipeline,
                preset="minimal",
                causal=True,
                priority=True,
            )
            self.assertEqual(
                stack.components, ("causal", "priority")
            )
            stack.close()

    async def test_unknown_preset_and_component_are_rejected(self):
        """未知预设与拼错的组件覆盖不能静默生效。"""
        with tempfile.TemporaryDirectory() as directory:
            pipeline = Pipeline(
                llm_provider=None,
                context_builder=ContextBuilder(),
                role_store=JsonRoleStore(Path(directory)),
                game_input=None,
                game_output=_Game(),
            )
            with self.assertRaisesRegex(ValueError, "未知预设"):
                install_preset(pipeline, preset="missing")
            with self.assertRaisesRegex(ValueError, "未知预设组件"):
                build_game_session(
                    adapter=HeadlessGameAdapter(),
                    input_adapter=BroadcastAdapter(lambda event: ["x"]),
                    llm_provider=MockProvider(),
                    context_builder=ContextBuilder(),
                    role_store=JsonRoleStore(Path(directory)),
                    preset="minimal",
                    propogation=True,
                )
            await pipeline.close()

    async def test_minimal_has_no_plugins(self):
        """minimal：只有核心机制，无默认插件。"""
        with tempfile.TemporaryDirectory() as directory:
            builder = ContextBuilder()
            for contributor in dialogue_sources("世界"):
                builder.register(contributor)
            game = _Game()
            pipeline = Pipeline(
                llm_provider=None,
                context_builder=builder,
                role_store=JsonRoleStore(Path(directory)),
                game_input=game,
                game_output=game,
            )
            stack = install_preset(pipeline, preset="minimal")
            self.assertEqual(stack.components, ())
            await pipeline.open_role(make_card("x"))
            capabilities = pipeline.snapshot()["plugins"]
            self.assertEqual(capabilities["activation_policies"], 0)
            self.assertEqual(capabilities["route_middlewares"], 0)
            self.assertEqual(capabilities["declarable_effects"], [])
            stack.close()


class GameSessionTest(unittest.IsolatedAsyncioTestCase):
    """游戏会话只依赖外层契约即可提交输入与查询状态。"""

    async def test_events_are_read_only_subscription_view(self):
        """会话事件只能订阅，不能广播伪造事实。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            session = GameSession(h.pipeline)
            opened = []
            session.events.on_event(RoleOpened, opened.append)
            self.assertFalse(hasattr(session.events, "emit"))
            await session.open_role(make_card("session-events"))
            self.assertEqual([event.role_id for event in opened], ["session-events"])

    async def test_perceive_role_forwards_defaults_and_meta(self):
        """会话感知封装保留默认 AUTO 与调用方 meta。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            session = GameSession(h.pipeline)
            seen = []
            api = h.pipeline.make_api()

            def capture(context):
                """记录激活上下文并放行。"""
                seen.append(context)
                return Activation.AUTO

            api.register_activation_policy(capture)
            result = await session.perceive_role(
                "blacksmith",
                {"text": "hello"},
                source_id="player",
                meta={"priority": 7},
            )
            self.assertIsNotNone(result)
            self.assertIs(seen[0].trigger.activation, Activation.AUTO)
            self.assertEqual(seen[0].trigger.meta, {"priority": 7})
            api.close()

    async def test_engine_event_is_adapted_before_submit(self):
        """统一入口先解析受众与适配，再交给 Pipeline 提交。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            session = GameSession(
                h.pipeline,
                input_adapter=BroadcastAdapter(
                    group_resolver({"room": ["blacksmith", "elder"]})
                ),
            )
            results = await session.submit_engine_event(
                EngineEvent(
                    source_id="world",
                    audience="room",
                    payload={"text": "灯灭了", "custom": 1},
                    activation=Activation.NEVER,
                )
            )
            self.assertEqual(results, [None, None])
            for role_id in ("blacksmith", "elder"):
                entry = session.get_role_history(role_id)[0]
                self.assertEqual(entry.kind, "observation")
                self.assertEqual(entry.payload["custom"], 1)

    async def test_engine_event_requires_adapter(self):
        """未配置输入适配器时明确报错，不静默丢失事件。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            session = GameSession(h.pipeline)
            with self.assertRaises(RuntimeError):
                await session.submit_engine_event(EngineEvent())

    async def test_lifecycle_is_delegated(self):
        """会话启动与停止委托给适配器生命周期。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            adapter = HeadlessGameAdapter()
            session = GameSession(h.pipeline, lifecycle=adapter)
            await session.start()
            await session.stop()
            self.assertTrue(adapter.started)
            self.assertTrue(adapter.stopped)

    async def test_stop_cleans_adapter_when_preset_close_fails(self):
        """预设关闭失败时，适配器停止仍会被执行。"""
        class BrokenStack:
            """模拟预设清理失败。"""

            def close(self) -> None:
                """抛出清理异常。"""
                raise RuntimeError("close boom")

        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            adapter = HeadlessGameAdapter()
            session = GameSession(
                h.pipeline,
                lifecycle=adapter,
                preset_stack=BrokenStack(),
            )
            with self.assertRaises(RuntimeError):
                await session.stop()
            self.assertTrue(adapter.stopped)

    async def test_stop_closes_runtime_and_is_idempotent(self):
        """停止会话会关闭角色与调度器，重复停止不再改变状态。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            session = GameSession(h.pipeline)
            await session.open_role(make_card("x"))
            await session.stop()
            self.assertEqual(session.list_role_ids(), ())
            with self.assertRaises(RuntimeError):
                await session.open_role(make_card("x"))
            await session.stop()

    async def test_session_forwards_topology_and_effect_commands(self):
        """会话门面薄封装改边与唯一效果入口。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            session = GameSession(h.pipeline)
            await session.open_role(make_card("x"))
            await session.update_edge("x", "x", {"visible": True})
            self.assertIn(
                {"source": "x", "target": "x"},
                session.snapshot()["topology"]["edges"],
            )
            receipt = await session.deliver_effect(
                Effect("game", "x", "cancel", reason="test")
            )
            self.assertTrue(receipt.accepted)
            self.assertEqual(receipt.reason, "canceled")

    async def test_state_port_is_optional_and_explicit(self):
        """未配置状态端口时，导入导出明确报错。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            session = GameSession(h.pipeline)
            with self.assertRaises(RuntimeError):
                session.export_game_state()
            with self.assertRaises(RuntimeError):
                session.import_game_state({})

    async def test_headless_adapter_completes_full_session(self):
        """无控制台适配器从装配、输入、回合到动作输出完整跑通。"""
        with tempfile.TemporaryDirectory() as directory:
            builder = ContextBuilder()
            for contributor in dialogue_sources("世界"):
                builder.register(contributor)
            adapter = HeadlessGameAdapter()
            adapter.role_views["blacksmith"] = {
                "my_location": "square",
                "time_of_day": "day",
            }
            session = build_game_session(
                adapter=adapter,
                input_adapter=BroadcastAdapter(lambda event: ["blacksmith"]),
                llm_provider=MockProvider(),
                context_builder=builder,
                role_store=JsonRoleStore(Path(directory)),
                preset="standard",
            )
            await session.open_role(make_card("blacksmith"))
            results = await session.submit_engine_event(
                EngineEvent(
                    source_id="player",
                    audience="blacksmith",
                    payload={"text": "你好"},
                    intent=REPLY,
                    activation=Activation.AUTO,
                )
            )
            await session.wait_idle()
            self.assertIsNotNone(results[0])
            self.assertTrue(results[0].response.say)
            self.assertTrue(
                any(isinstance(action, Say) for _, action in adapter.received)
            )
            state = session.export_game_state()
            adapter.state["changed"] = True
            session.import_game_state(state)
            self.assertNotIn("changed", adapter.state)
            await session.stop()

    async def test_builder_assembles_session_and_closes_preset(self):
        """便捷装配函数组合默认栈，停止会话时释放预设与适配器。"""
        with tempfile.TemporaryDirectory() as directory:
            builder = ContextBuilder()
            for contributor in dialogue_sources("世界"):
                builder.register(contributor)
            adapter = HeadlessGameAdapter()
            session = build_game_session(
                adapter=adapter,
                input_adapter=BroadcastAdapter(lambda event: ["x"]),
                llm_provider=MockProvider(),
                context_builder=builder,
                role_store=JsonRoleStore(Path(directory)),
            )
            await session.open_role(make_card("x"))
            self.assertGreaterEqual(
                session.snapshot()["plugins"]["activation_policies"], 1
            )
            await session.start()
            await session.stop()
            self.assertTrue(adapter.started)
            self.assertTrue(adapter.stopped)
            self.assertEqual(
                session.snapshot()["plugins"]["activation_policies"], 0
            )


class PipelineCloseTest(unittest.IsolatedAsyncioTestCase):
    """组合根关闭顺序与资源所有权。"""

    async def test_close_closes_provider_when_runtime_close_fails(self):
        """runtime 关闭失败不能跳过组合根拥有的 provider。"""
        class Provider(MockProvider):
            """带关闭标记的离线 provider。"""

            def __init__(self) -> None:
                """初始化 provider 与关闭状态。"""
                super().__init__()
                self.closed = False

            async def close(self) -> None:
                """记录 provider 已关闭。"""
                self.closed = True

        class FailingRuntime(SingleRuntime):
            """模拟 runtime 关闭失败。"""

            async def close(self, reason: str = "runtime_closed") -> None:
                """抛出关闭异常。"""
                raise RuntimeError("runtime close failed")

        with tempfile.TemporaryDirectory() as directory:
            provider = Provider()
            pipeline = Pipeline(
                llm_provider=provider,
                context_builder=ContextBuilder(),
                role_store=JsonRoleStore(Path(directory)),
                game_input=None,
                game_output=_Game(),
                runtime_cls=FailingRuntime,
            )
            with self.assertRaisesRegex(RuntimeError, "runtime close failed"):
                await pipeline.close()
            self.assertTrue(provider.closed)


class GameOutputContractTest(unittest.IsolatedAsyncioTestCase):
    """动作执行回执保留拒绝原因与外部句柄。"""

    async def test_dispatcher_preserves_rejection_reason(self):
        """游戏拒绝动作时，观测事件保留结构化回执原因。"""
        adapter = HeadlessGameAdapter()
        events = EventStream()
        rejected = []
        events.on_event(ActionRejected, rejected.append)
        dispatcher = ActionDispatcher(adapter, BoundaryHooks(), events)
        executed = await dispatcher.dispatch(
            "blacksmith",
            GameResponse(None, [Emote("wave")]),
            turn_id="turn:1",
        )
        self.assertEqual(executed, [])
        self.assertEqual(rejected[-1].reason, "unsupported_action")

    async def test_dispatcher_exposes_action_receipt(self):
        """动作执行事件携带外部句柄与结构化结果。"""
        adapter = HeadlessGameAdapter()
        events = EventStream()
        executed = []
        events.on_event(ActionExecuted, executed.append)
        dispatcher = ActionDispatcher(adapter, BoundaryHooks(), events)
        await dispatcher.dispatch(
            "blacksmith",
            GameResponse("你好", []),
            turn_id="turn:1",
        )
        self.assertEqual(executed[-1].handle, "say:1")
        self.assertEqual(executed[-1].data, {})

    async def test_successful_action_returns_external_handle(self):
        """参考适配器成功执行 Say 时返回外部句柄。"""
        adapter = HeadlessGameAdapter()
        outcome = await adapter.execute("blacksmith", Say("你好"))
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.handle, "say:1")
        self.assertEqual(adapter.received, [("blacksmith", Say("你好"))])
