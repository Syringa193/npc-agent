"""Pipeline 与 GameSession 测试：预设、边界、门面生命周期及动作回执。"""


import asyncio
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from conversation.actions import Emote, Say
from conversation.role.context.builder import ContextBuilder
from conversation.role.context.sources import dialogue_sources
from conversation.role.store.record_store import (
    JsonRecordStore,
    MemoryRecordStore,
)
from conversation.role.types import HistoryEntry, LLMRequest, LLMResponse
from conversation.runtime import SingleRuntime
from conversation.turn_events import (
    ActionExecuted,
    ActionRejected,
    InboundEventDropped,
    ObservationRecorded,
    RoleOpened,
)
from conversation.types import (
    ActionDispatchError,
    Activation,
    ActivationDecision,
    Effect,
    EventStream,
    GameResponse,
    InboundDrop,
    RecoveryAction,
    TurnAbortOutcome,
)
from inbound import BroadcastAdapter, EngineEvent, direct_event, group_resolver
from interfaces import ActionContext, BoundaryHooks
from outbound import ActionDispatcher
from pipeline import (
    GameSession,
    Pipeline,
    build_context_builder,
    build_context_sources,
    build_game_session,
    build_openai_provider,
    install_preset,
    open_record_store,
)
from pipeline.channels import ChannelPlan, apply_channel_plan
from tests.support.game_adapters import HeadlessGameAdapter
from tests.support.harness import build as build_scenario
from tests.support.mock_provider import MockProvider
from tests.support.roles import make_card


class CountingProvider:
    """统计模型调用次数。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回一句固定台词。"""
        self.calls += 1
        return LLMResponse(text='{"say": "话", "actions": []}')


class GatedProvider(CountingProvider):
    """调用后等待显式放行的 provider。"""

    def __init__(self) -> None:
        """创建闸门。"""
        super().__init__()
        self.gate = asyncio.Event()

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """计数后等待放行。"""
        self.calls += 1
        await self.gate.wait()
        return LLMResponse(text='{"say": "话", "actions": []}')


class RoleAwareProvider(CountingProvider):
    """按系统提示里的角色名记录实际调用顺序。"""

    def __init__(self) -> None:
        """初始化调用计数与角色顺序。"""
        super().__init__()
        self.roles: list[str] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """记录角色后返回固定台词。"""
        system = "\n".join(
            message.content
            for message in request.messages
            if message.role == "system"
        )
        self.roles.append("Alice" if "Alice" in system else "Bob")
        return await super().complete(request)


class RoleUpdateProvider(CountingProvider):
    """每次响应都带一个可提交与一个越界角色更新。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回带 card/configs 更新的合法信封。"""
        self.calls += 1
        return LLMResponse(
            text=json.dumps(
                {
                    "say": "话",
                    "actions": [],
                    "role_updates": [
                        {
                            "field": "card",
                            "value": {"data": {"mood": "test"}},
                        },
                        {
                            "field": "configs",
                            "value": {"private": {"x": 1}},
                        },
                    ],
                },
                ensure_ascii=False,
            )
        )


class TriggerCaptureProvider(CountingProvider):
    """记录模型实际收到的本轮触发文本。"""

    def __init__(self) -> None:
        """初始化调用计数与触发记录。"""
        super().__init__()
        self.triggers: list[str] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """记录触发后返回固定台词。"""
        trigger = next(
            (
                message.content
                for message in request.messages
                if message.role == "system"
                and message.content.startswith("[本轮触发]")
            ),
            "",
        )
        self.triggers.append(trigger)
        return await super().complete(request)


class BlockingProvider(CountingProvider):
    """首次调用阻塞，用于制造忙节点与 pending 合并。"""

    def __init__(self) -> None:
        """初始化调用计数与同步事件。"""
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """第一轮等待放行，后续立即返回。"""
        self.calls += 1
        if self.calls == 1:
            self.started.set()
            await self.release.wait()
            return LLMResponse(text='{"say": "第一轮", "actions": []}')
        return LLMResponse(text='{"say": "合并轮", "actions": []}')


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
            h.events.on_event(InboundEventDropped, dropped.append)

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

    async def test_middleware_transforms_and_drops_effects(self):
        """输入中间件可变换 Effect，也可带原因丢弃。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingProvider()
            h = await build_scenario(provider, save_dir=directory)
            dropped = []
            h.events.on_event(InboundEventDropped, dropped.append)
            api = h.pipeline.interface_api()

            def middleware(event):
                """变换 Effect 的开放数据，并丢弃指定文本。"""
                if not isinstance(event, Effect):
                    return event
                if event.data.get("text") == "drop":
                    return InboundDrop(event, "blocked_by_middleware")
                return replace(
                    event,
                    data={**event.data, "text": "rewritten"},
                )

            api.on_inbound_middleware(middleware)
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
                    if entry.kind == "message"
                ],
                ["rewritten"],
            )
            self.assertEqual(provider.calls, 1)
            self.assertEqual(
                [event.reason for event in dropped],
                ["blocked_by_middleware"],
            )
            api.close()

    async def test_invalid_middleware_replacement_is_dropped(self):
        """中间件返回标量替换值时整条输入丢弃，不能把异常抛给游戏。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingProvider()
            h = await build_scenario(provider, save_dir=directory)
            dropped = []
            h.events.on_event(InboundEventDropped, dropped.append)
            api = h.pipeline.interface_api()
            api.on_inbound_middleware(lambda event: "not-an-event")

            result = await h.pipeline.submit(
                direct_event(
                    "blacksmith", {"text": "hello"}, source_id="player"
                )
            )

            self.assertIsNone(result)
            self.assertEqual(provider.calls, 0)
            self.assertEqual(
                [event.reason for event in dropped],
                ["inbound_middleware_invalid"],
            )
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


class DefaultsTest(unittest.IsolatedAsyncioTestCase):
    """预设档位与逐项开关。"""

    async def test_standard_components(self):
        """standard：actions/card_updates/activation/propagation/audience。"""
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
                ),
            )

    async def test_full_requires_explicit_permissions(self):
        """full 不再从活角色隐式推导权限。"""
        with tempfile.TemporaryDirectory() as directory:
            builder = ContextBuilder()
            for contributor in dialogue_sources("世界"):
                builder.register(contributor)
            game = HeadlessGameAdapter()
            pipeline = Pipeline(
                llm_provider=None,
                context_builder=builder,
                record_store=JsonRecordStore(Path(directory) / "records.jsonl"),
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
                record_store=JsonRecordStore(Path(directory) / "records.jsonl"),
                game_input=None,
                game_output=HeadlessGameAdapter(),
            )
            with self.assertRaisesRegex(ValueError, "未知预设"):
                install_preset(pipeline, preset="missing")
            with self.assertRaisesRegex(ValueError, "未知预设组件"):
                build_game_session(
                    adapter=HeadlessGameAdapter(),
                    input_adapter=BroadcastAdapter(lambda event: ["x"]),
                    llm_provider=MockProvider(),
                    context_builder=ContextBuilder(),
                    record_store=JsonRecordStore(Path(directory) / "records.jsonl"),
                    preset="minimal",
                    propogation=True,
                )
            await pipeline.close()



class DeveloperVerbTest(unittest.IsolatedAsyncioTestCase):
    """开发者级动词：广播、传播控制、角色变更与说话者来源。"""

    async def _build(
        self,
        provider,
        roles=(("a", "Alice"), ("b", "Bob")),
        configs: dict | None = None,
    ):
        """装配双角色标准会话并登记清理。"""
        builder = ContextBuilder()
        for contributor in dialogue_sources("测试世界"):
            builder.register(contributor)
        session = build_game_session(
            adapter=HeadlessGameAdapter(),
            input_adapter=BroadcastAdapter(lambda event: []),
            llm_provider=provider,
            context_builder=builder,
            record_store=MemoryRecordStore(),
            preset="standard",
            max_concurrent_turns=2,
        )
        self.addAsyncCleanup(session.stop)
        for role_id, name in roles:
            await session.open_role(
                make_card(role_id, name=name),
                configs=(configs or {}).get(role_id, {}),
            )
        return session

    async def test_announce_broadcasts_without_activation(self):
        """announce 逐角色记录，默认不开回合，空文本明确拒绝。"""
        provider = CountingProvider()
        session = await self._build(provider)

        results = await session.announce(
            "钟声响了", roles=["a", "b"], activation=Activation.NEVER
        )
        self.assertEqual(len(results), 2)
        self.assertTrue(all(result.delivered for result in results))
        self.assertEqual(provider.calls, 0)
        for role_id in ("a", "b"):
            history = session.get_role_history(role_id) or ()
            self.assertTrue(
                any(
                    entry.kind == "world_event"
                    and entry.payload.get("text") == "钟声响了"
                    for entry in history
                )
            )

        empty = await session.announce("", roles=["a"])
        self.assertFalse(empty[0].delivered)
        self.assertEqual(empty[0].reason, "empty_text")

    async def test_announce_controls_reply_audience_and_whisper(self):
        """broadcast 也能约束收件人回应的受众与匿名，并校验抢占搭配。"""
        provider = CountingProvider()
        session = await self._build(provider)
        await session.connect("a", "b", bidirectional=False)
        with self.assertRaisesRegex(ValueError, "interrupt"):
            await session.announce("集合", roles=["a"], interrupt=True)

        results = await session.announce(
            "集合",
            roles=["a"],
            activation=Activation.FORCE,
            audience=["b"],
            whisper=True,
            max_depth=1,
            speech_activation=Activation.NEVER,
        )
        await session.wait_idle()
        self.assertTrue(results[0].delivered)
        speech = [
            entry
            for entry in (session.get_role_history("b") or ())
            if entry.kind == "speech"
        ]
        self.assertTrue(speech)
        self.assertIsNone(speech[-1].source_id)
        self.assertIn("有人", speech[-1].payload["text"])

    async def test_announce_reuses_iterable_audience_for_every_recipient(self):
        """广播的 audience 生成器只能被消费一次，不能只作用于首个收件人。"""
        provider = CountingProvider()
        session = await self._build(
            provider,
            roles=(("a", "Alice"), ("b", "Bob"), ("c", "Carol")),
        )
        await session.connect("a", "b", bidirectional=False)
        await session.connect("c", "b", bidirectional=False)

        results = await session.announce(
            "集合",
            roles=["a", "c"],
            activation=Activation.FORCE,
            audience=(role for role in ["b"]),
            max_depth=1,
            speech_activation=Activation.NEVER,
        )
        await session.wait_idle()
        self.assertEqual(provider.calls, 2)
        self.assertTrue(all(result.delivered for result in results))
        heard = {
            entry.source_id
            for entry in (session.get_role_history("b") or ())
            if entry.kind == "speech" and entry.source_id in {"a", "c"}
        }
        self.assertEqual(heard, {"a", "c"})

    async def test_max_depth_and_speech_activation_control_cascade(self):
        """max_depth 截断传播，speech_activation 决定听众只听/可回/必回。"""
        provider = RoleAwareProvider()
        session = await self._build(provider)
        await session.connect("a", "b", bidirectional=False)

        await session.ask("a", "第一句", max_depth=0)
        self.assertEqual(provider.roles, ["Alice"])

        await session.ask(
            "a", "第二句", max_depth=1,
            speech_activation=Activation.FORCE,
        )
        await session.wait_idle()
        self.assertEqual(provider.roles, ["Alice", "Alice", "Bob"])

        await session.ask(
            "a", "第三句", max_depth=1,
            speech_activation=Activation.NEVER,
        )
        await session.wait_idle()
        self.assertEqual(
            provider.roles, ["Alice", "Alice", "Bob", "Alice"]
        )
        b_speech = [
            entry
            for entry in (session.get_role_history("b") or ())
            if entry.kind == "speech" and entry.source_id == "a"
        ]
        self.assertEqual(len(b_speech), 2)

    async def test_changes_include_committed_and_rejected_updates(self):
        """InteractionResult.changes 同时返回已提交与越界字段。"""
        provider = RoleUpdateProvider()
        session = await self._build(provider)

        result = await session.ask("a", "你好", max_depth=0)
        summary = {
            (change.field, change.accepted, change.reason)
            for change in result.changes
        }
        self.assertEqual(
            summary,
            {
                ("card", True, ""),
                ("configs.private", False, "write_policy"),
            },
        )
        self.assertEqual(
            session.get_role_view("a").card.data, {"mood": "test"}
        )

    async def test_speech_trigger_has_source_and_whisper_stays_anonymous(self):
        """可见发言的 trigger 带来源；悄悄话不暴露来源。"""
        provider = TriggerCaptureProvider()
        session = await self._build(provider)
        await session.connect("a", "b", bidirectional=False)

        await session.ask("a", "你好", max_depth=1)
        await session.wait_idle()
        speech_triggers = [
            trigger for trigger in provider.triggers if "话" in trigger
        ]
        self.assertTrue(speech_triggers)
        self.assertTrue(
            all('"source_id": "a"' in trigger for trigger in speech_triggers)
        )

        await session.say(
            "a", "b", "secret-marker",
            activation=Activation.FORCE,
            whisper=True,
            max_depth=0,
        )
        secret_triggers = [
            trigger
            for trigger in provider.triggers
            if "secret-marker" in trigger
        ]
        self.assertTrue(secret_triggers)
        self.assertTrue(
            all("source_id" not in trigger for trigger in secret_triggers)
        )

    async def test_pending_merge_keeps_minimum_depth(self):
        """软 pending 合批时取最小传播深度，不能把静默请求放大成公开。"""
        provider = BlockingProvider()
        session = await self._build(
            provider,
            configs={"a": {"context": {"max_refresh_rounds": 0}}},
        )
        await session.connect("a", "b", bidirectional=False)

        first = asyncio.create_task(
            session.ask("a", "第一轮", max_depth=0)
        )
        await asyncio.wait_for(provider.started.wait(), 1.0)
        second = asyncio.create_task(
            session.notify("a", "第二条", max_depth=0)
        )
        third = asyncio.create_task(
            session.notify("a", "第三条", max_depth=8)
        )
        await asyncio.sleep(0.05)
        provider.release.set()
        await asyncio.wait_for(first, 2.0)
        await asyncio.wait_for(second, 2.0)
        await asyncio.wait_for(third, 2.0)
        await session.wait_idle()

        self.assertEqual(provider.calls, 2)
        b_speech = [
            entry
            for entry in (session.get_role_history("b") or ())
            if entry.kind == "speech"
        ]
        self.assertEqual(b_speech, [])

    async def test_pending_merge_prefers_never_activation(self):
        """合批里任一方要求 NEVER 时，听众只记录、不因另一条 FORCE 而开工。"""
        provider = BlockingProvider()
        session = await self._build(
            provider,
            configs={"a": {"context": {"max_refresh_rounds": 0}}},
        )
        await session.connect("a", "b", bidirectional=False)

        first = asyncio.create_task(
            session.ask("a", "第一轮", max_depth=0)
        )
        await asyncio.wait_for(provider.started.wait(), 1.0)
        second = asyncio.create_task(
            session.notify(
                "a", "只听",
                max_depth=8,
                speech_activation=Activation.NEVER,
            )
        )
        third = asyncio.create_task(
            session.notify(
                "a", "必须回",
                max_depth=8,
                speech_activation=Activation.FORCE,
            )
        )
        await asyncio.sleep(0.05)
        provider.release.set()
        await asyncio.wait_for(first, 2.0)
        await asyncio.wait_for(second, 2.0)
        await asyncio.wait_for(third, 2.0)
        await session.wait_idle()

        self.assertEqual(provider.calls, 2)
        b_speech = [
            entry
            for entry in (session.get_role_history("b") or ())
            if entry.kind == "speech" and entry.source_id == "a"
        ]
        self.assertEqual(len(b_speech), 1)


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
                self.assertEqual(entry.kind, "world_event")
                self.assertEqual(entry.payload["custom"], 1)

            seen = []
            api = h.pipeline.make_api()

            def capture(context):
                """记录默认激活与调用方元数据。"""
                seen.append(context)
                return ActivationDecision(True, reason="captured")

            api.register_activation_policy(capture)
            result = await session.perceive_role(
                "blacksmith",
                {"text": "hello"},
                source_id="player",
                meta={"priority": 7},
            )
            self.assertIsNotNone(result)
            self.assertIs(seen[0].trigger.activation, Activation.AUTO)
            self.assertEqual(seen[0].trigger.meta["priority"], 7)
            self.assertTrue(
                seen[0].trigger.meta["trace_id"].startswith("trace:")
            )
            api.close()



    async def test_broadcast_idempotency_key_is_scoped_per_recipient(self):
        """广播同一 EngineEvent 时，每个收件人都能收到一次且重复提交只记一次。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            session = GameSession(
                h.pipeline,
                input_adapter=BroadcastAdapter(
                    group_resolver({"room": ["blacksmith", "elder"]})
                ),
            )
            event = EngineEvent(
                source_id="world",
                audience="room",
                payload={"text": "灯灭了"},
                activation=Activation.NEVER,
                idempotency_key="world:1",
            )
            await session.submit_engine_event(event)
            for role_id in ("blacksmith", "elder"):
                history = session.get_role_history(role_id) or ()
                self.assertEqual(
                    [entry.payload.get("text") for entry in history],
                    ["灯灭了"],
                )
            await session.submit_engine_event(event)
            for role_id in ("blacksmith", "elder"):
                history = session.get_role_history(role_id) or ()
                self.assertEqual(
                    [entry.payload.get("text") for entry in history],
                    ["灯灭了"],
                )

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
            with self.assertRaisesRegex(RuntimeError, "不能重新启动"):
                await session.start()
            await session.stop()


    async def test_start_is_idempotent(self):
        """重复 start 只启动一次适配器生命周期。"""
        class CountingLifecycle(HeadlessGameAdapter):
            """统计 start 调用次数的适配器。"""

            def __init__(self) -> None:
                """初始化父类与调用计数。"""
                super().__init__()
                self.starts = 0

            async def start(self) -> None:
                """记录启动并交给父类。"""
                self.starts += 1
                await super().start()

        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            adapter = CountingLifecycle()
            session = GameSession(h.pipeline, lifecycle=adapter)
            await session.start()
            await session.start()
            self.assertEqual(adapter.starts, 1)
            await session.stop()

    async def test_build_forwards_timeout_and_recovery_policy(self):
        """build_game_session 把处理超时与恢复策略传给 Pipeline。"""
        policy = lambda turn: RecoveryAction.REPAIR

        with tempfile.TemporaryDirectory() as directory:
            builder = ContextBuilder()
            for contributor in dialogue_sources("世界"):
                builder.register(contributor)
            session = build_game_session(
                adapter=HeadlessGameAdapter(),
                input_adapter=BroadcastAdapter(lambda event: []),
                llm_provider=MockProvider(),
                context_builder=builder,
                record_store=JsonRecordStore(Path(directory) / "records.jsonl"),
                processing_timeout_seconds=0.25,
                recovery_policy=policy,
            )
            runtime = session._pipeline.runtime
            self.assertEqual(runtime.processing_timeout_seconds, 0.25)
            self.assertIs(runtime._recovery_policy, policy)
            await session.stop()

    async def test_session_forwards_abort_turn(self):
        """GameSession.abort_turn 转发到 runtime，调用方拿到 None。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = GatedProvider()
            h = await build_scenario(provider, save_dir=directory)
            session = GameSession(h.pipeline)
            await session.open_role(make_card("blacksmith"))
            running = asyncio.create_task(
                session.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    message_role="user",
                )
            )
            for _ in range(200):
                if provider.calls >= 1:
                    break
                await asyncio.sleep(0.01)
            outcome = await session.abort_turn("blacksmith")
            self.assertIs(outcome, TurnAbortOutcome.ABORTED)
            self.assertIsNone(
                await asyncio.wait_for(running, timeout=1.0)
            )
            await h.pipeline.close()

    async def test_session_forwards_recovery_resolutions(self):
        """GameSession 的 resolve_action/resolve_effect 能清空恢复报告。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingProvider(), save_dir=directory)
            await h.pipeline.close()
            h.store.append(
                "action_intent",
                {
                    "role_id": "blacksmith",
                    "turn_id": "blacksmith:1",
                    "action_id": "blacksmith:1:action:0",
                    "action_type": "Say",
                    "action": {"text": "x"},
                },
            )
            h.store.append(
                "effect_intent",
                {
                    "role_id": "blacksmith",
                    "source_id": "player",
                    "kind": "perceive",
                    "turn_id": "t-1",
                    "idempotency_key": "effect-1",
                },
            )
            h2 = await build_scenario(CountingProvider(), save_dir=directory)
            session = GameSession(h2.pipeline)
            self.assertEqual(len(session.recovery_report.actions), 1)
            self.assertEqual(len(session.recovery_report.effects), 1)
            session.resolve_action(
                "blacksmith",
                "blacksmith:1",
                "blacksmith:1:action:0",
                ok=False,
                reason="interrupted",
            )
            session.resolve_effect("effect-1", delivered=True)
            self.assertEqual(session.recovery_report.actions, ())
            self.assertEqual(session.recovery_report.effects, ())
            await h2.pipeline.close()

    async def test_session_registers_history_renderer(self):
        """GameSession.register_history_renderer 影响实际写入的历史条目。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            session = GameSession(h.pipeline)
            await session.open_role(make_card("blacksmith"))

            def render(observation):
                """把自定义感官渲染成角色视角条目。"""
                return HistoryEntry(
                    "custom_sense",
                    {"text": f"custom:{observation.content.get('text')}"},
                    lane="user",
                )

            session.register_history_renderer("custom_sense", render)
            await session.deliver_effect(
                Effect(
                    "game",
                    "blacksmith",
                    "perceive",
                    data={"text": "vibration"},
                    activation=Activation.NEVER,
                    meta={
                        "event_kind": "custom_sense",
                        "modality": "tactile",
                        "relation": "direct",
                    },
                )
            )
            entry = session.get_role_history("blacksmith")[0]
            self.assertEqual(entry.kind, "custom_sense")
            self.assertEqual(entry.payload["text"], "custom:vibration")
            await h.pipeline.close()

    async def test_optional_capabilities_fail_explicitly(self):
        """未配置输入适配器或状态端口时，相关调用明确报错。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            session = GameSession(h.pipeline)
            with self.assertRaises(RuntimeError):
                await session.submit_engine_event(EngineEvent())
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
                record_store=JsonRecordStore(Path(directory) / "records.jsonl"),
                preset="standard",
            )
            await session.open_role(make_card("blacksmith"))
            results = await session.submit_engine_event(
                EngineEvent(
                    source_id="player",
                    audience="blacksmith",
                    payload={"text": "你好"},
                    message_role="user",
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
                record_store=JsonRecordStore(Path(directory) / "records.jsonl"),
            )
            await session.open_role(make_card("x"))
            capabilities = session.snapshot()["plugins"]
            self.assertTrue(capabilities["default_activation"])
            self.assertEqual(capabilities["role_activation_overrides"], 0)
            await session.start()
            await session.stop()
            self.assertTrue(adapter.started)
            self.assertTrue(adapter.stopped)
            capabilities = session.snapshot()["plugins"]
            self.assertFalse(capabilities["default_activation"])
            self.assertEqual(capabilities["role_activation_overrides"], 0)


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
                record_store=JsonRecordStore(Path(directory) / "records.jsonl"),
                game_input=None,
                game_output=HeadlessGameAdapter(),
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

    async def test_invalid_receipt_is_recorded_and_raises_dispatch_error(self):
        """输出端口返回非 ActionResult 时落失败事实，并保留已执行前缀。"""
        class InvalidPort:
            """返回空回执的故障输出端口。"""

            async def execute(self, role_id, action):
                """返回非法回执。"""
                return None

        records = MemoryRecordStore()
        dispatcher = ActionDispatcher(
            InvalidPort(), BoundaryHooks(), EventStream(), records
        )
        with self.assertRaises(ActionDispatchError):
            await dispatcher.dispatch(
                "blacksmith",
                GameResponse(None, [Emote("wave")]),
                turn_id="turn:1",
            )
        results = records.read(kind="action_result")
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].data["ok"])
        self.assertIn("ActionResult", results[0].data["reason"])


class ChannelPlanTest(unittest.IsolatedAsyncioTestCase):
    """装配期通道计划只记录显式边与权限。"""

    async def test_add_replace_remove_and_apply(self):
        """同边以后一次为准，删除同步权限，应用按顺序调用 update_edge。"""
        plan = ChannelPlan()
        plan.add("a", "b", can_activate=True, visible=False)
        plan.add("a", "b", can_activate=False)
        plan.add("b", "a")
        plan.remove("b", "a")
        self.assertEqual(plan.edges, [("a", "b", {"can_activate": False})])
        self.assertEqual(
            plan.permissions, {("a", "b"): {"can_activate": False}}
        )

        class Target:
            """记录 update_edge 调用的替身。"""

            def __init__(self) -> None:
                """初始化空调用列表。"""
                self.calls = []

            async def update_edge(
                self, source_id, target_id, config=None, reason=""
            ):
                """记录一次边应用。"""
                self.calls.append((source_id, target_id, config))

        target = Target()
        await apply_channel_plan(target, plan)
        self.assertEqual(
            target.calls, [("a", "b", {"can_activate": False})]
        )


class AssemblyContractTest(unittest.IsolatedAsyncioTestCase):
    """便捷装配的前置校验与门面转发完整性。"""

    async def test_build_session_validates_before_assembly(self):
        """预设名与权限前置错误在创建 Pipeline 前抛出，不留半装配资源。"""
        kwargs = dict(
            adapter=HeadlessGameAdapter(),
            input_adapter=BroadcastAdapter(lambda event: ["x"]),
            llm_provider=MockProvider(),
            context_builder=ContextBuilder(),
        )
        with mock.patch("pipeline.assembly.Pipeline") as pipeline_cls:
            with self.assertRaisesRegex(ValueError, "未知预设"):
                build_game_session(preset="missing", **kwargs)
            with self.assertRaisesRegex(ValueError, "channel_permissions"):
                build_game_session(preset="full", **kwargs)
            with self.assertRaisesRegex(ValueError, "不接受组件覆盖"):
                build_game_session(preset=None, actions=True, **kwargs)
            pipeline_cls.assert_not_called()

    async def test_build_session_forwards_tool_gateway(self):
        """便捷装配把自定义 tool_gateway 透传给 Pipeline。"""
        gateway = object()
        with mock.patch("pipeline.assembly.Pipeline") as pipeline_cls:
            build_game_session(
                adapter=HeadlessGameAdapter(),
                input_adapter=BroadcastAdapter(lambda event: ["x"]),
                llm_provider=MockProvider(),
                context_builder=ContextBuilder(),
                tool_gateway=gateway,
                preset=None,
            )
            self.assertIs(pipeline_cls.call_args.kwargs["tool_gateway"], gateway)

    async def test_build_session_forwards_runtime_kwargs(self):
        """便捷装配把会议等 runtime 专属参数透传给 Pipeline。"""
        runtime_kwargs = {"meeting_limits": object()}
        with mock.patch("pipeline.assembly.Pipeline") as pipeline_cls:
            build_game_session(
                adapter=HeadlessGameAdapter(),
                input_adapter=BroadcastAdapter(lambda event: ["x"]),
                llm_provider=MockProvider(),
                context_builder=ContextBuilder(),
                runtime_kwargs=runtime_kwargs,
                preset=None,
            )
            self.assertIs(
                pipeline_cls.call_args.kwargs["runtime_kwargs"], runtime_kwargs
            )

    async def test_session_forwards_context_source_and_permissions(self):
        """GameSession 转发长期来源注册与整表权限启用。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            session = GameSession(h.pipeline)
            contributor = object()
            with mock.patch.object(
                h.pipeline, "register_context_source"
            ) as register:
                session.register_context_source(contributor)
                register.assert_called_once_with(contributor)
            permissions = {("blacksmith", "elder"): {"can_activate": True}}
            with mock.patch.object(
                h.pipeline.runtime, "enable_channel_permissions"
            ) as enable:
                session.enable_channel_permissions(permissions)
                enable.assert_called_once_with(permissions)


class PipelineSdkTest(unittest.TestCase):
    """pipeline 公开 SDK 面与工厂回归。"""

    def test_exports_are_canonical_objects(self):
        """公开导出必须是下层同一对象，不能是复制类型。"""
        import pipeline as sdk
        from conversation.role.types import RoleCard as CanonRoleCard
        from conversation.turn_events import TurnCompleted as CanonTurnCompleted
        from conversation.types import Activation as CanonActivation

        self.assertIs(sdk.RoleCard, CanonRoleCard)
        self.assertIs(sdk.Activation, CanonActivation)
        self.assertIs(sdk.events.TurnCompleted, CanonTurnCompleted)
        self.assertIs(sdk.open_record_store, open_record_store)

    def test_context_factories_cover_standard_sources(self):
        """标准来源集合可由宿主按自己的顺序组合。"""
        sources = build_context_sources("港口")
        for name in (
            "instructions",
            "lore",
            "persona",
            "secrets",
            "goals",
            "history",
            "game_view",
            "role_state",
        ):
            self.assertIsNotNone(getattr(sources, name))
        builder = build_context_builder(
            [sources.instructions, sources.persona, sources.role_state]
        )
        self.assertTrue(hasattr(builder, "build"))

    def test_open_record_store_roundtrip(self):
        """memory / sqlite 工厂返回可用的 StoreProtocol。"""
        memory = open_record_store("memory")
        record = memory.append("kind", {"value": 1})
        self.assertEqual(memory.read(after_seq=record.seq - 1)[-1].kind, "kind")
        with tempfile.TemporaryDirectory() as directory:
            store = open_record_store(
                "sqlite", Path(directory) / "records.sqlite3"
            )
            try:
                sqlite_record = store.append("kind", {"value": 2})
                self.assertEqual(
                    store.read(after_seq=sqlite_record.seq - 1)[-1].data,
                    {"value": 2},
                )
            finally:
                close = getattr(store, "close", None)
                if close is not None:
                    close()

    def test_open_record_store_rejects_bad_input(self):
        """未知后端与缺失路径必须明确拒绝。"""
        with self.assertRaisesRegex(ValueError, "未知记录存储"):
            open_record_store("missing")
        with self.assertRaisesRegex(ValueError, "需要显式路径"):
            open_record_store("sqlite")

    def test_build_openai_provider_requires_env(self):
        """真实模型只从环境变量读取连接参数。"""
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "NPC_LLM_BASE_URL"):
                build_openai_provider()

    def test_build_openai_provider_wraps_retry(self):
        """默认 provider 套分类重试，内部类由工厂构造。"""
        env = {
            "NPC_LLM_BASE_URL": "http://example.invalid",
            "NPC_LLM_API_KEY": "key",
            "NPC_LLM_MODEL": "model",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch(
                "conversation.role.provider.openai.OpenAICompatProvider"
            ) as provider_cls:
                with mock.patch(
                    "pipeline.factories.RetryingProvider"
                ) as retry_cls:
                    inner = object()
                    provider_cls.return_value = inner
                    result = build_openai_provider()
                    provider_cls.assert_called_once()
                    retry_cls.assert_called_once_with(inner)
                    self.assertIs(result, retry_cls.return_value)


class EnvironmentTest(unittest.IsolatedAsyncioTestCase):
    """GameSession.environment 的感知、补丁、受众与激活语义。"""

    async def _build(
        self,
        *,
        preset: str = "standard",
        roles: tuple[str, ...] = ("alice", "bob"),
        data: dict | None = None,
    ):
        """装配一个离线会话并打开指定角色。"""
        provider = CountingProvider()
        session = build_game_session(
            adapter=HeadlessGameAdapter(),
            input_adapter=BroadcastAdapter(lambda event: []),
            llm_provider=provider,
            context_builder=ContextBuilder(),
            record_store=MemoryRecordStore(),
            preset=preset,
            max_concurrent_turns=2,
        )
        self.addAsyncCleanup(session.stop)
        for role_id in roles:
            await session.open_role(
                make_card(role_id, data=dict(data or {}))
            )
        return session, provider

    @staticmethod
    def _result_for(results, role_id: str):
        """从批量回执中取出指定角色。"""
        return next(result for result in results if result.role_id == role_id)

    async def test_inspect_exposes_stable_observation(self):
        """inspect 把角色活动、拓扑、调度、用量与恢复投影成只读合同。"""
        session, _ = await self._build()
        snapshot = session.inspect()
        payload = snapshot.to_dict()
        self.assertEqual(
            set(payload),
            {"roles", "topology", "scheduler", "usage", "recovery"},
        )
        self.assertEqual(
            [item["role_id"] for item in payload["roles"]],
            ["alice", "bob"],
        )
        self.assertTrue(all(item["slot_state"] == "idle" for item in payload["roles"]))
        self.assertEqual(
            set(payload["topology"]["members"]), {"alice", "bob"}
        )
        self.assertEqual(payload["scheduler"]["limit"], 2)
        self.assertIn("session", payload["usage"])
        self.assertIn("cache", payload["recovery"])
        payload["roles"][0]["role_id"] = "changed"
        self.assertEqual(session.inspect().roles[0]["role_id"], "alice")

    async def test_environment_records_and_patches_without_activating(self):
        """默认 NEVER 只记录感知并应用补丁，不调用模型。"""
        session, provider = await self._build(data={"hp": 10, "speed": 1.0})
        observed = []
        session.events.on_event(
            ObservationRecorded, lambda event: observed.append(event)
        )
        results = await session.environment(
            "rain",
            {"text": "下雨了"},
            patch={"data": {"hp": 9, "speed": 0.8}},
        )
        self.assertEqual(provider.calls, 0)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(result.delivered for result in results))
        alice = self._result_for(results, "alice")
        self.assertTrue(
            any(
                change.field == "data" and change.accepted
                for change in alice.changes
            )
        )
        view = session.get_role_view("alice")
        self.assertEqual(view.card.data, {"hp": 9, "speed": 0.8})
        history = session.get_role_history("alice") or ()
        self.assertTrue(any("下雨了" in entry.text for entry in history))
        self.assertTrue(
            any(event.event_kind == "rain" for event in observed)
        )

    async def test_environment_audience_and_force_activation(self):
        """显式受众只投递目标；FORCE 会真实开回合。"""
        session, provider = await self._build()
        results = await session.environment(
            "bell",
            {"text": "钟声响起"},
            audience="alice",
            activation=Activation.FORCE,
            wait=True,
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].role_id, "alice")
        self.assertIsNotNone(results[0].turn)
        self.assertEqual(provider.calls, 1)
        bob_history = session.get_role_history("bob") or ()
        self.assertFalse(any("钟声响起" in entry.text for entry in bob_history))

    async def test_environment_event_id_prevents_double_patch(self):
        """同一 event_id 不会二次应用补丁。"""
        session, _ = await self._build(roles=("alice",), data={"hp": 10})
        await session.environment(
            "rain",
            {"text": "下雨了"},
            audience="alice",
            patch={"data": {"hp": 9}},
            event_id="rain-1",
        )
        session.update_role_card("alice", {"data": {"hp": 5}})
        await session.environment(
            "rain",
            {"text": "下雨了"},
            audience="alice",
            patch={"data": {"hp": 9}},
            event_id="rain-1",
        )
        self.assertEqual(session.get_role_view("alice").card.data, {"hp": 5})

    async def test_environment_patch_rejected_without_card_updates(self):
        """minimal 预设缺少 card_updates 时补丁拒绝，但感知仍记录。"""
        session, _ = await self._build(
            preset="minimal", roles=("alice",), data={"hp": 10}
        )
        results = await session.environment(
            "rain",
            {"text": "下雨了"},
            audience="alice",
            patch={"data": {"hp": 9}},
        )
        self.assertTrue(results[0].delivered)
        self.assertEqual(session.get_role_view("alice").card.data, {"hp": 10})
        self.assertTrue(
            any(
                change.field == "data" and not change.accepted
                for change in results[0].changes
            )
        )


class StudioTemplateContractTest(unittest.TestCase):
    """Studio 模板与默认激活策略的配置键一致性。"""

    def test_template_activation_config_matches_policy(self) -> None:
        """模板激活配置使用策略实际读取的 threshold 键。"""
        from conversation.activation import ActivationSettings
        from studio.templates import make_template

        data = make_template("game")
        for role in data["roles"]:
            config = role["plugin_config"]["activation"]
            policy = ActivationSettings.from_dict(config)
            self.assertEqual(policy.threshold, config["threshold"])
            self.assertNotIn("salience_threshold", config)
