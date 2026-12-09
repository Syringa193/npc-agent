"""Runtime 机制测试：准入、调度、提交围栏、取消、关闭与流式输出。"""

import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from conversation.actions import Emote, Say
from conversation.role.agent.tools import ToolRegistry
from conversation.role.context.builder import ContextBuilder
from conversation.role.context.sources import dialogue_sources
from conversation.role.store.record_store import JsonRecordStore, MemoryRecordStore
from conversation.runtime.recovery import (
    LedgerState,
    fold_action_outbox,
    fold_restart_intents,
    incomplete_turns,
    load_recovery_cache,
    outbox_actions,
)
from conversation.role.types import (
    HistoryEntry,
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
    RolePatch,
    RoleUpdate,
    StepCommands,
    ToolCall,
    ToolResult,
    TurnPhase,
    TurnStarted,
    TurnToken,
)
from conversation.runtime.role_runtime import PendingActivation
from conversation.scheduler import QueueFullError, Scheduler
from conversation.scheduler.causal import CausalPolicy
from conversation.scheduler.priority import PriorityRule
from conversation.scheduler.rules import CompositeRule
from conversation.turn_events import (
    ActivationDeferred,
    ActivationDropped,
    ActivationMerged,
    CancelTooLate,
    CompensationNeeded,
    EffectApplied,
    EffectDelivered,
    EffectDropped,
    EffectRecoveryNeeded,
    EffectRejected,
    RolePatchCommitted,
    OutputDispatched,
    OutputDispatchFailed,
    OutputQueued,
    OutputSkipped,
    PartialStepCommitted,
    ResponseParsed,
    RoleClosed,
    TicketCanceled,
    TurnAborted,
    TurnCompleted,
    TurnRecovered,
    TurnSettled,
)
from conversation.effects import internal_cancel
from conversation.types import (
    Activation,
    ActivationDecision,
    AdmissionTicket,
    TurnAbortOutcome,
    Effect,
    EffectResult,
    EventStream,
    GameView,
    SlotState,
)
from outbound.output_port import ActionResult
from pipeline import ActionRecoveryCoordinator, Pipeline, install_preset
from tests.support.fakes import perceive_trigger, suspended_turn
from tests.support.harness import build as build_scenario
from tests.support.roles import make_card


class CountingSpeak:
    """每次返回递增台词，并记录调用次数与请求。"""

    def __init__(self) -> None:
        """初始化调用计数与请求列表。"""
        self.calls = 0
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """记录请求并返回一句话。"""
        self.calls += 1
        self.requests.append(request)
        return LLMResponse(
            text=json.dumps(
                {"say": f"say{self.calls}", "actions": []}, ensure_ascii=False
            )
        )


class _ReadSpyStore:
    """记录读取参数的存储包装，用于验证快进路径。"""

    def __init__(self, store) -> None:
        """绑定底层存储并创建调用记录。"""
        self._store = store
        self.reads: list[tuple[int, str | None]] = []

    def append(self, kind, data):
        """转发追加。"""
        return self._store.append(kind, data)

    def append_many(self, items):
        """转发批量追加。"""
        return self._store.append_many(items)

    def read(self, *, after_seq=0, limit=None, kind=None):
        """记录参数后转发读取。"""
        self.reads.append((after_seq, kind))
        return self._store.read(after_seq=after_seq, limit=limit, kind=kind)

    @property
    def latest_seq(self) -> int:
        """转发末端序号。"""
        return self._store.latest_seq


class _FlakyReadStore(_ReadSpyStore):
    """第一次全量读取失败，用于验证对账可重试。"""

    def __init__(self, store) -> None:
        """绑定底层存储并设置一次性失败标记。"""
        super().__init__(store)
        self.fail_next = True

    def read(self, *, after_seq=0, limit=None, kind=None):
        """第一次无过滤全量读取抛错，之后正常转发。"""
        if self.fail_next and after_seq == 0 and kind is None:
            self.fail_next = False
            raise OSError("startup read failed")
        return super().read(after_seq=after_seq, limit=limit, kind=kind)


class UsageSpeak(CountingSpeak):
    """返回固定台词并携带 provider usage。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """计数后返回带 usage 的响应。"""
        self.calls += 1
        return LLMResponse(
            text=json.dumps({"say": "usage", "actions": []}),
            usage={
                "prompt_tokens": 5,
                "completion_tokens": 3,
                "total_tokens": 8,
            },
        )


class CachedUsageSpeak(CountingSpeak):
    """返回带缓存用量与模型名的固定响应。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """计数后返回带缓存字段的 usage。"""
        self.calls += 1
        return LLMResponse(
            text=json.dumps({"say": "cached", "actions": []}),
            model="priced-model",
            usage={
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15,
                "cache_read_tokens": 4,
                "cache_write_tokens": 2,
            },
        )


class FirstEffectThenSecond:
    """第一次返回带阻塞 effect 的台词，第二次返回普通台词。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """按调用次数返回不同响应。"""
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(
                text=json.dumps(
                    {
                        "say": "first",
                        "actions": [],
                        "effects": [
                            {"kind": "block", "target": "elder"}
                        ],
                    },
                    ensure_ascii=False,
                )
            )
        return LLMResponse(
            text=json.dumps(
                {"say": "second", "actions": []}, ensure_ascii=False
            )
        )


class AdmissionTest(unittest.IsolatedAsyncioTestCase):
    """准入阶段与 settle 边界。"""

    async def test_trigger_observation_is_not_duplicated_in_history(self):
        """当前触发只在尾部出现一次，历史投影排除对应观察。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingSpeak()
            h = await build_scenario(provider, save_dir=directory)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "unique-trigger"},
                source_id="player",
                message_role="user",
            )
            self.assertIsNotNone(result)
            messages = provider.requests[0].messages
            self.assertEqual(
                sum(
                    1
                    for message in messages
                    if "unique-trigger" in message.content
                ),
                1,
            )
            self.assertEqual(messages[-1].role, "user")
            self.assertEqual(
                messages[-1].content.splitlines()[0],
                "unique-trigger",
            )
            self.assertEqual(len(h.pipeline.get_role_history("blacksmith")), 2)

    async def test_cancel_between_admit_and_schedule_resolves_none(self):
        """发票后尚未入队时取消，也必须落定回执并清空账本。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            node = h.pipeline.runtime.get_role_runtime("blacksmith")
            future = asyncio.get_running_loop().create_future()
            node._admit(
                Effect("game", "blacksmith", "perceive", data={"text": "race"}),
                0,
                [future],
            )
            await node.cancel("race_cancel")
            await asyncio.wait_for(node.wait_idle(), 1)
            self.assertTrue(future.done())
            self.assertIsNone(future.result())
            self.assertIsNone(node.current_ticket)

    async def test_required_pending_reported_alongside_precommit_turn(self):
        """必跑 pending 不因悬空回合被抑制；可选意图仍只在空闲形状报告。"""
        state = LedgerState("npc")
        state.open_turn = {
            "turn_id": "npc:1",
            "committed": False,
            "trigger": None,
        }
        state.pending = {
            "required": True,
            "observation_seq": 5,
            "trigger": None,
        }
        turns = incomplete_turns({"npc": state})
        self.assertEqual(
            sorted(turn.status for turn in turns),
            ["pending", "started_precommit"],
        )
        state.pending["required"] = False
        turns = incomplete_turns({"npc": state})
        self.assertEqual(
            [turn.status for turn in turns], ["started_precommit"]
        )

    async def test_concurrent_first_open_reconciles_once(self):
        """并发首次 open_role 共享同一次启动对账，不重复修复。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            runtime = h.pipeline.runtime
            calls = []
            original = runtime._reconcile_startup

            async def counting():
                """记录对账次数并让出控制权放大竞态窗口。"""
                calls.append(1)
                await asyncio.sleep(0.02)
                await original()

            with patch.object(runtime, "_reconcile_startup", counting):
                runtime._recovered = False
                await asyncio.gather(
                    runtime.open_role(make_card("extra_a")),
                    runtime.open_role(make_card("extra_b")),
                )
            self.assertEqual(len(calls), 1)

    async def test_cancel_bypasses_slow_activation_gate(self):
        """激活策略等待期间，内部取消不被入口锁阻塞。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            entered = asyncio.Event()
            release = asyncio.Event()

            async def strategy(context):
                """模拟慢策略，等待测试释放。"""
                entered.set()
                await release.wait()
                return ActivationDecision(True, reason="slow")

            h.pipeline.set_role_activation_strategy("blacksmith", strategy)
            task = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "慢策略"},
                    source_id="game",
                    activation=Activation.AUTO,
                )
            )
            await asyncio.wait_for(entered.wait(), 1)
            await asyncio.wait_for(h.pipeline.cancel_role("blacksmith"), 1)
            release.set()
            self.assertIsNone(await asyncio.wait_for(task, 1))
            self.assertFalse(
                [
                    entry
                    for entry in h.pipeline.get_role_history("blacksmith")
                    if entry.kind == "speech"
                ]
            )
            await asyncio.wait_for(h.pipeline.wait_idle(), 1)
            await h.pipeline.close()

    async def test_observer_can_reenter_same_role_without_deadlock(self):
        """EffectApplied 观察者向同一角色投递观察不会与入口锁互锁。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            fired = False

            async def reenter(event):
                """第一次观察时向同一角色再投递一条只记录效果。"""
                nonlocal fired
                if fired or event.effect.target_id != "blacksmith":
                    return
                fired = True
                await h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "嵌套观察"},
                    source_id="observer",
                    activation=Activation.NEVER,
                )

            h.events.on_event(EffectApplied, reenter)
            await asyncio.wait_for(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "外层观察"},
                    source_id="game",
                    activation=Activation.NEVER,
                ),
                1,
            )
            texts = [
                entry.payload.get("text")
                for entry in h.pipeline.get_role_history("blacksmith")
                if entry.kind == "message"
            ]
            self.assertIn("外层观察", texts)
            self.assertIn("嵌套观察", texts)
            await h.pipeline.close()

    async def test_settle_recheck_remerges_when_input_races(self):
        """settle 二次裁决让出期间新输入出票后，旧意图重新合并而非双票。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            node = h.pipeline.runtime.get_role_runtime("blacksmith")
            entered = asyncio.Event()
            release = asyncio.Event()

            async def strategy(context):
                """二次裁决在窗口内让出控制权。"""
                entered.set()
                await release.wait()
                return ActivationDecision(True, reason="reraced")

            h.pipeline.set_role_activation_strategy("blacksmith", strategy)
            trigger = Effect(
                "game", "blacksmith", "perceive", data={"text": "旧意图"}
            )
            node._pending = PendingActivation(
                trigger=trigger, observation_seq=999, futures=[]
            )
            task = asyncio.create_task(node._release_pending(None))
            await asyncio.wait_for(entered.wait(), 1)
            raced = node._admit(
                Effect(
                    "game", "blacksmith", "perceive", data={"text": "新输入"}
                ),
                0,
                [],
            )
            release.set()
            await asyncio.wait_for(task, 1)
            self.assertIs(node.current_ticket, raced)
            self.assertIsNotNone(node._pending)
            self.assertEqual(
                node._pending.trigger.data["text"], "旧意图"
            )
            node._pending = None
            await node.cancel("cleanup")
            await h.pipeline.wait_idle()

    async def test_wait_idle_observes_pre_enqueue_ticket(self):
        """runtime.wait_idle 必须看到已发票但尚未进入调度器的任务。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingSpeak()
            h = await build_scenario(provider, save_dir=directory)
            node = h.pipeline.runtime.get_role_runtime("blacksmith")
            future = asyncio.get_running_loop().create_future()
            node._admit(
                Effect("game", "blacksmith", "perceive", data={"text": "race"}),
                0,
                [future],
            )
            await asyncio.wait_for(h.pipeline.runtime.wait_idle(), timeout=1)
            self.assertTrue(future.done())
            self.assertIsNotNone(future.result())
            self.assertEqual(provider.calls, 1)
            self.assertEqual(node.slot_state, SlotState.IDLE)

    async def test_replace_pre_enqueue_ticket_releases_pending_once(self):
        """换票覆盖未入队窗口时，新 pending 只释放一次且最终执行。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)

            async def yield_on_defer(event: ActivationDeferred) -> None:
                """在暂缓事件处让出循环，放大旧票结算窗口。"""
                await asyncio.sleep(0)

            h.events.on_event(ActivationDeferred, yield_on_defer)
            node = h.pipeline.runtime.get_role_runtime("blacksmith")
            old_future = asyncio.get_running_loop().create_future()
            node._admit(
                Effect("game", "blacksmith", "perceive", data={"text": "old"}),
                0,
                [old_future],
            )
            new_future, reason, _ = await node._request_activation(
                Effect(
                    "game",
                    "blacksmith",
                    "perceive",
                    data={"text": "new"},
                    activation=Activation.FORCE,
                ),
                0,
                node._cancel_epoch,
            )
            self.assertEqual(reason, "queued")
            await asyncio.wait_for(node.wait_idle(), 2)
            self.assertTrue(old_future.done())
            self.assertIsNone(old_future.result())
            self.assertTrue(new_future.done())
            self.assertIsNotNone(new_future.result())
            self.assertIsNone(node.current_ticket)
            self.assertIsNone(node.pending)

    async def test_external_and_internal_sources_do_not_collide_with_role_ids(self):
        """内部命令与缺省外部来源不能与名为 runtime/game 的角色发生自目标碰撞。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            await h.pipeline.open_role(make_card("runtime"))
            await h.pipeline.open_role(make_card("game"))
            await h.pipeline.cancel_role("runtime")
            result = await h.pipeline.perceive_role(
                "runtime",
                {"goal": "hello"},
                source_id="game",
                activation=Activation.FORCE,
            )
            self.assertIsNotNone(result)
            self.assertTrue(result.response.say)
            result = await h.pipeline.perceive_role(
                "game",
                {"goal": "hello"},
                activation=Activation.FORCE,
            )
            self.assertIsNotNone(result)
            self.assertTrue(result.response.say)

    async def test_queued_defer_is_merged_when_turn_sees_observation(self):
        """排队期间到达的非紧急激活被当前回合看到后不再另开回合。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingSpeak()
            h = await build_scenario(
                provider, save_dir=directory, max_concurrent_turns=1
            )
            ready = {"go": False}
            api = h.pipeline.make_api()
            api.register_scheduler_readiness(
                lambda ticket: ready["go"]
            )
            merged = []
            h.events.on_event(ActivationMerged, merged.append)

            first = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    message_role="user",
                )
            )
            await asyncio.sleep(0.05)
            self.assertEqual(provider.calls, 0)
            second = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "note"},
                    source_id="world",
                    message_role="system",
                )
            )
            await asyncio.sleep(0.05)

            ready["go"] = True
            api.views.scheduler.wake()
            result = await asyncio.wait_for(first, timeout=1.0)
            merged_result = await asyncio.wait_for(second, timeout=1.0)
            self.assertIs(merged_result, result)
            await h.pipeline.wait_idle()
            await asyncio.sleep(0.05)

            self.assertEqual(provider.calls, 1)
            self.assertEqual(result.response.say, "say1")
            history = h.pipeline.get_role_history("blacksmith")
            self.assertEqual(
                [entry.kind for entry in history],
                ["message", "message", "speech"],
            )
            self.assertEqual(result.knowledge_upto, history[1].seq)
            self.assertGreater(history[2].seq, result.knowledge_upto)
            self.assertEqual(
                [event.reason for event in merged], ["knowledge_seen"]
            )
            api.close()

    async def test_required_pending_runs_even_when_refresh_step_saw_it(self):
        """必跑消息被刷新步看到后仍要再跑一轮，不能被知识水位合并。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = RuntimeIntegrityGatedSpeak()
            h = await build_scenario(provider, save_dir=directory)
            merged = []
            h.events.on_event(ActivationMerged, merged.append)

            first = asyncio.create_task(
                h.pipeline.perceive_role(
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
            self.assertEqual(provider.calls, 1)
            required = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "must"},
                    source_id="player",
                    message_role="user",
                    activation=Activation.FORCE,
                )
            )
            await asyncio.sleep(0.05)
            provider.gate.set()
            first_result = await asyncio.wait_for(first, timeout=2.0)
            required_result = await asyncio.wait_for(required, timeout=2.0)
            await h.pipeline.wait_idle()

            self.assertIsNotNone(first_result)
            self.assertIsNotNone(required_result)
            self.assertIsNot(first_result, required_result)
            self.assertEqual(provider.calls, 3)
            self.assertEqual(merged, [])
            self.assertEqual(
                [
                    entry.payload.get("text")
                    for entry in h.pipeline.get_role_history("blacksmith")
                ].count("must"),
                1,
            )

    async def test_wait_idle_ignores_held_ticket_and_soft_pending(self):
        """持留票 + 软 pending 不会让 wait_idle 阻塞或空转。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingSpeak()
            h = await build_scenario(
                provider, save_dir=directory, max_concurrent_turns=1
            )
            ready = {"go": False}
            api = h.pipeline.make_api()
            api.register_scheduler_readiness(lambda ticket: ready["go"])
            node = h.pipeline.runtime.get_role_runtime("blacksmith")

            first = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    message_role="user",
                )
            )
            for _ in range(200):
                if node.current_ticket is not None:
                    break
                await asyncio.sleep(0.01)
            self.assertIsNotNone(node.current_ticket)
            second = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "note"},
                    source_id="world",
                    message_role="system",
                )
            )
            for _ in range(200):
                if node.pending is not None:
                    break
                await asyncio.sleep(0.01)
            self.assertIsNotNone(node.pending)

            await asyncio.wait_for(h.pipeline.wait_idle(), timeout=1.0)
            self.assertEqual(provider.calls, 0)

            ready["go"] = True
            api.views.scheduler.wake()
            first_result = await asyncio.wait_for(first, timeout=1.0)
            second_result = await asyncio.wait_for(second, timeout=1.0)
            await asyncio.wait_for(h.pipeline.wait_idle(), timeout=1.0)
            self.assertEqual(provider.calls, 1)
            self.assertIs(second_result, first_result)
            api.close()

    async def test_settle_recheck_window_actions(self):
        """settle 二次裁决窗口：wait_idle 等待，cancel 丢弃，abort 保留。"""
        for mode in (
            "wait",
            "cancel_all",
            "cancel_turn",
            "abort",
            "close",
            "reject",
        ):
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as directory:
                    provider = FirstEffectThenSecond()
                    h = await build_scenario(provider, save_dir=directory)
                    api = h.pipeline.make_api()
                    entered = asyncio.Event()
                    release = asyncio.Event()
                    recheck_entered = asyncio.Event()
                    release_recheck = asyncio.Event()
                    dropped = []
                    h.events.on_event(ActivationDropped, dropped.append)

                    async def block(node, effect):
                        """在目标角色里阻塞效果投递。"""
                        entered.set()
                        await release.wait()
                        return EffectResult(False, "released")

                    async def strategy(context):
                        """recheck 时阻塞；reject 模式返回否决。"""
                        if context.recheck:
                            recheck_entered.set()
                            await release_recheck.wait()
                            if mode == "reject":
                                return ActivationDecision(
                                    False, reason="recheck_denied"
                                )
                        return ActivationDecision(True, reason="test")

                    api.register_effect("block", block, declarable=True)
                    h.pipeline.set_default_activation_strategy(strategy)
                    try:
                        first = asyncio.create_task(
                            h.pipeline.perceive_role(
                                "blacksmith",
                                {"text": "go"},
                                source_id="player",
                                message_role="user",
                            )
                        )
                        await asyncio.wait_for(entered.wait(), timeout=1.0)
                        second = asyncio.create_task(
                            h.pipeline.perceive_role(
                                "blacksmith",
                                {"text": "soft"},
                                source_id="world",
                                message_role="system",
                            )
                        )
                        await asyncio.sleep(0.05)
                        release.set()
                        await asyncio.wait_for(
                            recheck_entered.wait(), timeout=1.0
                        )

                        if mode == "wait":
                            waiter = asyncio.create_task(
                                h.pipeline.wait_idle()
                            )
                            await asyncio.sleep(0.1)
                            self.assertFalse(waiter.done())
                            release_recheck.set()
                            await asyncio.wait_for(waiter, timeout=2.0)
                            first_result = await asyncio.wait_for(
                                first, timeout=1.0
                            )
                            second_result = await asyncio.wait_for(
                                second, timeout=2.0
                            )
                            self.assertEqual(
                                first_result.response.say, "first"
                            )
                            self.assertEqual(
                                second_result.response.say, "second"
                            )
                            self.assertEqual(provider.calls, 2)
                        elif mode == "cancel_all":
                            await h.pipeline.cancel_role(
                                "blacksmith", "user_cancel"
                            )
                            release_recheck.set()
                            first_result = await asyncio.wait_for(
                                first, timeout=1.0
                            )
                            self.assertEqual(
                                first_result.response.say, "first"
                            )
                            self.assertIsNone(
                                await asyncio.wait_for(second, timeout=1.0)
                            )
                            await asyncio.wait_for(
                                h.pipeline.wait_idle(), timeout=1.0
                            )
                            self.assertEqual(provider.calls, 1)
                            self.assertEqual(
                                [event.reason for event in dropped], ["all"]
                            )
                        elif mode == "cancel_turn":
                            await h.pipeline.deliver_effect(
                                internal_cancel(
                                    "blacksmith",
                                    "turn_cancel",
                                    scope="turn",
                                )
                            )
                            release_recheck.set()
                            first_result = await asyncio.wait_for(
                                first, timeout=1.0
                            )
                            self.assertEqual(
                                first_result.response.say, "first"
                            )
                            await asyncio.wait_for(
                                h.pipeline.wait_idle(), timeout=1.0
                            )
                            node = h.pipeline.runtime.get_role_runtime(
                                "blacksmith"
                            )
                            self.assertIsNotNone(node.pending)
                            self.assertFalse(second.done())
                            self.assertEqual(provider.calls, 1)
                            await h.pipeline.cancel_role(
                                "blacksmith", "cleanup"
                            )
                            self.assertIsNone(
                                await asyncio.wait_for(second, timeout=1.0)
                            )
                        elif mode == "close":
                            closing = asyncio.create_task(
                                h.pipeline.close_role(
                                    "blacksmith", "closing"
                                )
                            )
                            release_recheck.set()
                            first_result = await asyncio.wait_for(
                                first, timeout=1.0
                            )
                            self.assertEqual(
                                first_result.response.say, "first"
                            )
                            await asyncio.wait_for(closing, timeout=1.0)
                            self.assertIsNone(
                                await asyncio.wait_for(second, timeout=1.0)
                            )
                            self.assertIsNone(
                                h.pipeline.get_role_view("blacksmith")
                            )
                            self.assertEqual(provider.calls, 1)
                        elif mode == "reject":
                            release_recheck.set()
                            first_result = await asyncio.wait_for(
                                first, timeout=1.0
                            )
                            self.assertEqual(
                                first_result.response.say, "first"
                            )
                            self.assertIsNone(
                                await asyncio.wait_for(second, timeout=1.0)
                            )
                            await asyncio.wait_for(
                                h.pipeline.wait_idle(), timeout=1.0
                            )
                            self.assertEqual(provider.calls, 1)
                            self.assertEqual(
                                [event.reason for event in dropped],
                                ["recheck_denied"],
                            )
                        else:
                            self.assertEqual(
                                await h.pipeline.abort_turn("blacksmith"),
                                TurnAbortOutcome.NO_TURN,
                            )
                            release_recheck.set()
                            first_result = await asyncio.wait_for(
                                first, timeout=1.0
                            )
                            self.assertEqual(
                                first_result.response.say, "first"
                            )
                            await asyncio.wait_for(
                                h.pipeline.wait_idle(), timeout=1.0
                            )
                            node = h.pipeline.runtime.get_role_runtime(
                                "blacksmith"
                            )
                            self.assertIsNotNone(node.pending)
                            self.assertFalse(second.done())
                            self.assertEqual(provider.calls, 1)
                            await h.pipeline.cancel_role(
                                "blacksmith", "cleanup"
                            )
                            self.assertIsNone(
                                await asyncio.wait_for(second, timeout=1.0)
                            )
                    finally:
                        api.close()

    async def test_abort_preserves_hard_pending_until_next_input(self):
        """abort 保留硬 pending；空闲时新输入与它合并成一个必跑回合。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = RuntimeIntegrityGatedSpeak()
            h = await build_scenario(provider, save_dir=directory)

            first = asyncio.create_task(
                h.pipeline.perceive_role(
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
            required = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "must"},
                    source_id="player",
                    message_role="user",
                    activation=Activation.FORCE,
                )
            )
            await asyncio.sleep(0.05)

            self.assertEqual(
                await h.pipeline.abort_turn("blacksmith"),
                TurnAbortOutcome.ABORTED,
            )
            self.assertIsNone(await asyncio.wait_for(first, timeout=1.0))
            await asyncio.wait_for(h.pipeline.wait_idle(), timeout=1.0)

            node = h.pipeline.runtime.get_role_runtime("blacksmith")
            self.assertIsNotNone(node.pending)
            self.assertTrue(node.pending.required)
            self.assertFalse(required.done())
            self.assertEqual(provider.calls, 1)

            provider.gate.set()
            merged = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "next"},
                source_id="player",
                message_role="user",
            )
            await asyncio.wait_for(h.pipeline.wait_idle(), timeout=1.0)
            self.assertIsNotNone(merged)
            self.assertIs(
                await asyncio.wait_for(required, timeout=1.0), merged
            )
            self.assertEqual(provider.calls, 2)

    async def test_force_merges_idle_soft_pending_into_hard_ticket(self):
        """空闲软 pending 遇到 FORCE 时合并成必跑回合，两个调用方共享结果。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = RuntimeIntegrityGatedSpeak()
            h = await build_scenario(provider, save_dir=directory)

            first = asyncio.create_task(
                h.pipeline.perceive_role(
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
            soft = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "soft"},
                    source_id="world",
                    message_role="system",
                )
            )
            await asyncio.sleep(0.05)
            self.assertEqual(
                await h.pipeline.abort_turn("blacksmith"),
                TurnAbortOutcome.ABORTED,
            )
            self.assertIsNone(await asyncio.wait_for(first, timeout=1.0))
            await asyncio.wait_for(h.pipeline.wait_idle(), timeout=1.0)
            node = h.pipeline.runtime.get_role_runtime("blacksmith")
            self.assertIsNotNone(node.pending)
            self.assertFalse(node.pending.required)

            provider.gate.set()
            hard_result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "hard"},
                source_id="player",
                message_role="user",
                activation=Activation.FORCE,
            )
            await asyncio.wait_for(h.pipeline.wait_idle(), timeout=1.0)
            soft_result = await asyncio.wait_for(soft, timeout=1.0)
            self.assertIsNotNone(hard_result)
            self.assertIs(soft_result, hard_result)
            self.assertEqual(provider.calls, 2)
            ticket = h.store.read(kind="turn_ticket")[-1]
            self.assertTrue(ticket.data["required"])

    async def test_custom_observation_handler_participates_in_watermark_merge(self):
        """自定义 effect 写入观察后也带知识水位，当前回合看到时 pending 合并。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingSpeak()
            h = await build_scenario(
                provider, save_dir=directory, max_concurrent_turns=1
            )
            ready = {"go": False}
            api = h.pipeline.make_api()
            api.register_scheduler_readiness(
                lambda ticket: ready["go"]
            )
            merged = []
            h.events.on_event(ActivationMerged, merged.append)

            def observe(node, effect):
                """写入一条自定义观察并请求激活。"""
                node.record_observation(
                    HistoryEntry("observation", {"text": "custom note"})
                )
                return EffectResult(True, "observed")

            api.register_effect("note", observe)
            first = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    message_role="user",
                )
            )
            await asyncio.sleep(0.05)
            deferred = asyncio.create_task(
                h.pipeline.deliver_effect(
                    Effect(
                        "game",
                        "blacksmith",
                        "note",
                        activation=Activation.AUTO,
                    )
                )
            )
            await asyncio.sleep(0.05)
            ready["go"] = True
            api.views.scheduler.wake()
            first_result = await asyncio.wait_for(first, timeout=1.0)
            receipt = await asyncio.wait_for(deferred, timeout=1.0)
            await h.pipeline.wait_idle()
            self.assertIs(receipt.turn_result, first_result)
            self.assertEqual(provider.calls, 1)
            self.assertEqual(
                [event.reason for event in merged], ["knowledge_seen"]
            )
            api.close()

    async def test_canceled_caller_does_not_cancel_required_pending(self):
        """调用方取消等待只取消回执，不撤销 FORCE/replace 的必跑 pending。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = RuntimeIntegrityGatedSpeak()
            h = await build_scenario(provider, save_dir=directory)
            h.pipeline.update_role_card(
                "blacksmith", {"configs": {"context": {"max_refresh_rounds": 0}}}
            )
            settled = asyncio.Event()
            release_settle = asyncio.Event()

            async def block_settle(event):
                """在旧 Turn settle 事实处阻塞，制造取消调用方窗口。"""
                settled.set()
                await release_settle.wait()

            h.events.on_event(TurnSettled, block_settle)
            first = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    message_role="user",
                )
            )
            await asyncio.sleep(0.05)
            second = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "second"},
                    source_id="player",
                    message_role="user",
                    activation=Activation.FORCE,
                )
            )
            await asyncio.sleep(0.05)
            # 放行闸门让旧 Turn 走到 settle 围栏；required pending 尚未放行。
            provider.gate.set()
            await asyncio.wait_for(settled.wait(), timeout=1.0)
            second.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await second
            release_settle.set()
            first_result = await asyncio.wait_for(first, timeout=1.0)
            await asyncio.wait_for(h.pipeline.wait_idle(), timeout=1.0)
            self.assertEqual(first_result.response.say, "say1")
            self.assertEqual(provider.calls, 2)
            self.assertEqual(
                h.pipeline.get_role_history("blacksmith")[-1].payload,
                {"text": "say2"},
            )

    async def test_postcommit_activation_waits_for_settle(self):
        """提交后到达的激活只进 pending；旧回合输出并 settle 后才开新回合。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = FirstEffectThenSecond()
            h = await build_scenario(provider, save_dir=directory)
            entered = asyncio.Event()
            gate = asyncio.Event()
            api = h.pipeline.make_api()

            async def block(node, effect):
                """在目标角色里阻塞效果投递。"""
                entered.set()
                await gate.wait()
                return EffectResult(False, "released")

            api.register_effect("block", block, declarable=True)
            events = []
            h.events.on_event(
                TurnStarted, lambda event: events.append(("started", event.turn_id))
            )
            h.events.on_event(
                OutputDispatched,
                lambda event: events.append(("output", event.turn_id)),
            )
            h.events.on_event(
                TurnSettled,
                lambda event: events.append(("settled", event.turn_id)),
            )
            too_late = []
            h.events.on_event(CancelTooLate, too_late.append)

            first = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "go"},
                    source_id="player",
                    message_role="user",
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            second = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "again"},
                    source_id="player",
                    message_role="user",
                    meta={"urgent": True},
                )
            )
            await asyncio.sleep(0.05)
            self.assertEqual(provider.calls, 1)

            gate.set()
            first_result, second_result = await asyncio.gather(first, second)
            await h.pipeline.wait_idle()

            self.assertEqual(provider.calls, 2)
            self.assertEqual(first_result.response.say, "first")
            self.assertEqual(second_result.response.say, "second")
            # replace 不再取消活跃回合，因此不会产生 CancelTooLate。
            self.assertEqual(len(too_late), 0)
            first_id = first_result.turn_id
            second_id = second_result.turn_id
            self.assertLess(
                events.index(("settled", first_id)),
                events.index(("started", second_id)),
            )
            self.assertLess(
                events.index(("output", first_id)),
                events.index(("started", second_id)),
            )
            api.close()

    async def test_force_preempt_interrupts_running_turn(self):
        """FORCE+preempt 在提交点前中止当前 Turn，必跑工作随后执行。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = RuntimeIntegrityGatedSpeak()
            h = await build_scenario(provider, save_dir=directory)
            too_late = []
            h.events.on_event(CancelTooLate, too_late.append)

            first = asyncio.create_task(
                h.pipeline.perceive_role(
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
            self.assertEqual(provider.calls, 1)
            urgent = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "urgent"},
                    source_id="player",
                    message_role="user",
                    activation=Activation.FORCE,
                    preempt=True,
                )
            )
            await asyncio.sleep(0.05)
            provider.gate.set()

            self.assertIsNone(await asyncio.wait_for(first, timeout=2.0))
            urgent_result = await asyncio.wait_for(urgent, timeout=2.0)
            await h.pipeline.wait_idle()

            self.assertIsNotNone(urgent_result)
            self.assertEqual(provider.calls, 2)
            self.assertEqual(too_late, [])
            contents = [
                entry.payload.get("text")
                for entry in h.pipeline.get_role_history("blacksmith")
            ]
            self.assertIn("urgent", contents)

    async def test_force_preempt_after_commit_reports_too_late(self):
        """提交点后的抢占只报告 too_late，不伪装已打断。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = FirstEffectThenSecond()
            h = await build_scenario(provider, save_dir=directory)
            entered = asyncio.Event()
            gate = asyncio.Event()
            api = h.pipeline.make_api()

            async def block(node, effect):
                """在目标角色里阻塞效果投递。"""
                entered.set()
                await gate.wait()
                return EffectResult(False, "released")

            api.register_effect("block", block, declarable=True)
            too_late = []
            h.events.on_event(CancelTooLate, too_late.append)

            first = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "go"},
                    source_id="player",
                    message_role="user",
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            second = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "again"},
                    source_id="player",
                    message_role="user",
                    activation=Activation.FORCE,
                    preempt=True,
                )
            )
            await asyncio.sleep(0.05)
            self.assertEqual(provider.calls, 1)

            gate.set()
            first_result, second_result = await asyncio.gather(first, second)
            await h.pipeline.wait_idle()

            self.assertEqual(first_result.response.say, "first")
            self.assertEqual(second_result.response.say, "second")
            self.assertEqual(len(too_late), 1)
            self.assertEqual(too_late[0].reason, "too_late")
            api.close()

    async def test_self_target_effect_is_rejected(self):
        """角色不能把 effect 发给自己；该效果被拒绝且不影响回合提交。"""
        class SelfEffectSpeak:
            """返回一条指向自己的效果。"""

            async def complete(self, request) -> LLMResponse:
                """生成自目标效果。"""
                return LLMResponse(
                    text=json.dumps(
                        {
                            "say": "hi",
                            "actions": [],
                            "effects": [
                                {"kind": "selfping", "target": "blacksmith"}
                            ],
                        },
                        ensure_ascii=False,
                    )
                )

        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(SelfEffectSpeak(), save_dir=directory)
            api = h.pipeline.make_api()
            called = []
            dropped = []
            parsed = []
            h.events.on_event(EffectDropped, dropped.append)
            h.events.on_event(ResponseParsed, parsed.append)

            def handler(node, effect):
                """若被调用则记录。"""
                called.append(effect)
                return EffectResult(False, "ok")

            api.register_effect("selfping", handler, declarable=True)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "start"},
                source_id="player",
                message_role="user",
            )
            self.assertIsNotNone(result)
            self.assertEqual(called, [])
            self.assertEqual(result.effects, [])
            self.assertEqual(result.metrics["effect_dropped"], 1)
            self.assertEqual(dropped[-1].reason, "self_target")
            self.assertEqual(parsed[0].effects[0].target_id, "blacksmith")
            api.close()

    async def test_cancel_queued_admission_ticket_does_not_emit_turn_aborted(self):
        """撤销未叫号的票只发 TicketCanceled，不产生 TurnAborted。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(
                CountingSpeak(), save_dir=directory, max_concurrent_turns=1
            )
            api = h.pipeline.make_api()
            api.register_scheduler_readiness(lambda ticket: False)
            canceled = []
            aborted = []
            h.events.on_event(TicketCanceled, canceled.append)
            h.events.on_event(TurnAborted, aborted.append)

            running = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "wait"},
                    source_id="player",
                    message_role="user",
                )
            )
            await asyncio.sleep(0.05)
            await h.pipeline.cancel_role("blacksmith")
            self.assertIsNone(await asyncio.wait_for(running, timeout=1.0))
            self.assertEqual(len(canceled), 1)
            self.assertEqual(aborted, [])
            api.close()

    async def test_queued_admission_ticket_is_replaced_by_urgent_activation(self):
        """排队票被紧急激活换票；旧回执 None，新回合看到两条观察。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingSpeak()
            h = await build_scenario(
                provider, save_dir=directory, max_concurrent_turns=1
            )
            ready = {"go": False}
            api = h.pipeline.make_api()
            api.register_scheduler_readiness(
                lambda ticket: ready["go"]
            )
            canceled = []
            h.events.on_event(TicketCanceled, canceled.append)

            async def yielding_observer(event):
                """让出事件循环，暴露撤票与 pending 结算之间的竞态。"""
                await asyncio.sleep(0)

            h.events.on_event(TicketCanceled, yielding_observer)

            first = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    message_role="system",
                )
            )
            await asyncio.sleep(0.05)
            second = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "second"},
                    source_id="player",
                    message_role="user",
                    activation=Activation.FORCE,
                    preempt=True,
                )
            )
            await asyncio.sleep(0.05)
            ready["go"] = True
            api.views.scheduler.wake()

            self.assertIsNone(await asyncio.wait_for(first, timeout=1.0))
            result = await asyncio.wait_for(second, timeout=1.0)
            await h.pipeline.wait_idle()

            self.assertEqual(provider.calls, 1)
            self.assertEqual(result.response.say, "say1")
            self.assertEqual(len(canceled), 1)
            self.assertEqual(
                [
                    entry.kind
                    for entry in h.pipeline.get_role_history("blacksmith")
                ],
                ["message", "message", "speech"],
            )
            api.close()

    async def test_force_bypasses_activation_policy(self):
        """FORCE 跳过激活策略；普通 AUTO 会被策略拒绝。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingSpeak()
            h = await build_scenario(
                provider, save_dir=directory, max_concurrent_turns=1
            )
            ready = {"go": False}
            api = h.pipeline.make_api()
            api.register_scheduler_readiness(lambda ticket: ready["go"])
            api.register_activation_policy(
                lambda context: ActivationDecision(False, reason="test")
            )

            first = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    activation=Activation.AUTO,
                )
            )
            await asyncio.sleep(0.05)
            second = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "urgent"},
                    source_id="player",
                    activation=Activation.FORCE,
                )
            )
            await asyncio.sleep(0.05)
            ready["go"] = True
            api.views.scheduler.wake()

            self.assertIsNone(await asyncio.wait_for(first, timeout=1.0))
            result = await asyncio.wait_for(second, timeout=1.0)
            await h.pipeline.wait_idle()
            self.assertEqual(provider.calls, 1)
            self.assertEqual(result.response.say, "say1")
            api.close()


class RuntimeBackpressureTest(unittest.IsolatedAsyncioTestCase):
    """有界队列在 runtime 入口的丢弃与恢复事实。"""

    async def test_stall_policy_rejects_zero_queue_limit(self):
        """stall 的容量条件永远无法满足 0 上限，应在构造时拒绝。"""
        with self.assertRaisesRegex(ValueError, "max_queued"):
            Scheduler(EventStream(), max_queued=0, queue_policy="stall")

    async def test_queue_full_records_dropped_input_and_ticket(self):
        """排队满时新输入不进入 Turn，并留下可恢复的撤票与丢弃事实。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = RuntimeIntegrityGatedSpeak()
            h = await build_scenario(
                provider,
                save_dir=directory,
                max_concurrent_turns=1,
                max_queued_turns=1,
                queue_policy="discard",
            )
            await h.pipeline.open_role(make_card("extra"))

            first = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "第一"},
                    source_id="player",
                    message_role="user",
                    activation=Activation.FORCE,
                )
            )
            for _ in range(100):
                if provider.calls >= 1:
                    break
                await asyncio.sleep(0.01)
            second = asyncio.create_task(
                h.pipeline.perceive_role(
                    "elder",
                    {"text": "第二"},
                    source_id="player",
                    message_role="user",
                    activation=Activation.FORCE,
                )
            )
            await asyncio.sleep(0.05)
            dropped = await h.pipeline.perceive_role(
                "extra",
                {"text": "第三"},
                source_id="player",
                message_role="user",
                activation=Activation.FORCE,
            )
            self.assertIsNone(dropped)
            records = h.store.read()
            self.assertTrue(
                any(
                    record.kind == "input_dropped"
                    and record.data.get("reason") == "queue_full"
                    and record.data.get("target_id") == "extra"
                    for record in records
                )
            )
            self.assertTrue(
                any(
                    record.kind == "ticket_canceled"
                    and record.data.get("reason") == "queue_full"
                    for record in records
                )
            )
            provider.gate.set()
            results = await asyncio.gather(first, second)
            self.assertTrue(all(result is not None for result in results))
            await h.pipeline.wait_idle()
            await h.pipeline.close()


class RuntimeIntegrityGatedSpeak:
    """在闸门处阻塞的 provider。"""

    def __init__(self) -> None:
        """创建闸门与调用计数。"""
        self.gate = asyncio.Event()
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """计数后等待放行。"""
        self.calls += 1
        number = self.calls
        await self.gate.wait()
        return LLMResponse(
            text=json.dumps(
                {"say": f"say{number}", "actions": []}, ensure_ascii=False
            )
        )


class RuntimeIntegrityTest(unittest.IsolatedAsyncioTestCase):
    """单槽位、记录与顶替语义。"""

    async def test_postcommit_audit_failures_do_not_change_turn_result(self):
        """提交后审计记录失败不回滚已提交结果，也不吞掉完成事件。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            original = h.store.append

            def flaky(kind, data):
                """只让提交后的审计记录失败。"""
                if kind in {"role_patch_committed", "turn_completed"}:
                    raise OSError("audit unavailable")
                return original(kind, data)

            completed = []
            h.events.on_event(TurnCompleted, completed.append)
            with patch.object(h.store, "append", side_effect=flaky):
                result = await h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "你好"},
                    source_id="player",
                    message_role="user",
                )
            self.assertIsNotNone(result)
            self.assertTrue(result.executed)
            self.assertEqual(len(completed), 1)
            self.assertTrue(h.pipeline.get_role_history("blacksmith"))

    async def test_commit_precedes_output_and_completion_events(self):
        """公共路径严格按提交、输出排队、交付、完成顺序发布事实。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            order = []
            h.events.on_event(RolePatchCommitted, lambda event: order.append("committed"))
            h.events.on_event(OutputQueued, lambda event: order.append("queued"))
            h.events.on_event(OutputDispatched, lambda event: order.append("dispatched"))
            h.events.on_event(TurnCompleted, lambda event: order.append("completed"))
            completed = []
            h.events.on_event(TurnCompleted, completed.append)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好"},
                source_id="player",
                message_role="user",
            )
            self.assertEqual(
                order, ["committed", "queued", "dispatched", "completed"]
            )
            self.assertEqual(completed[0].trigger.data, {"text": "你好"})
            self.assertEqual(result.response.say, "say1")
            self.assertEqual(
                [
                    (entry.kind, entry.payload.get("text"))
                    for entry in h.pipeline.get_role_history("blacksmith")
                ],
                [("message", "你好"), ("speech", "say1")],
            )
            self.assertEqual(
                h.pipeline.get_role_view("blacksmith").speech_count, 1
            )

    async def test_running_replacement_commits_old_before_new(self):
        """运行中顶替：关闭刷新时旧 Turn 先提交，新意图等 settle 后再执行。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = RuntimeIntegrityGatedSpeak()
            h = await build_scenario(provider, save_dir=directory)
            h.pipeline.update_role_card(
                "blacksmith", {"configs": {"context": {"max_refresh_rounds": 0}}}
            )
            first = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    message_role="user",
                )
            )
            await asyncio.sleep(0.05)
            second = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "second"},
                    source_id="player",
                    message_role="user",
                    activation=Activation.FORCE,
                )
            )
            await asyncio.sleep(0.1)
            provider.gate.set()
            first_result = await first
            second_result = await second
            self.assertEqual(first_result.response.say, "say1")
            self.assertEqual(second_result.response.say, "say2")
            history = h.pipeline.get_role_history("blacksmith")
            self.assertEqual(
                [
                    (
                        entry.kind,
                        entry.payload.get("text"),
                    )
                    for entry in history
                ],
                [
                    ("message", "first"),
                    ("message", "second"),
                    ("speech", "say1"),
                    ("speech", "say2"),
                ],
            )
            await h.pipeline.wait_idle()

    async def test_non_activatable_observation_does_not_interrupt(self):
        """activation=NEVER：只记录观察，不打断在途回合。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = RuntimeIntegrityGatedSpeak()
            h = await build_scenario(provider, save_dir=directory)
            running = asyncio.create_task(
                h.pipeline.perceive_role(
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
            note = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "note"},
                source_id="world",
                activation=Activation.NEVER,
            )
            self.assertIsNone(note)
            self.assertEqual(provider.calls, 1)
            provider.gate.set()
            result = await running
            self.assertEqual(result.response.say, "say2")
            self.assertEqual(provider.calls, 2)
            history = h.pipeline.get_role_history("blacksmith")
            contents = [
                entry.payload.get("text")
                for entry in history
            ]
            self.assertIn("note", contents)
            await h.pipeline.wait_idle()

    async def test_deferred_speech_does_not_interrupt_and_merges(self):
        """非紧急节点影响：忙时缓冲，settle 后出票，调用方等待到真实结果。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = RuntimeIntegrityGatedSpeak()
            h = await build_scenario(provider, save_dir=directory)
            await h.pipeline.update_edge(
                "elder", "blacksmith", {"can_activate": True}
            )
            running = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    message_role="user",
                )
            )
            await asyncio.sleep(0.05)
            deferred_task = asyncio.create_task(
                h.pipeline.deliver_effect(
                    Effect(
                        source_id="elder",
                        target_id="blacksmith",
                        kind="speech",
                        data={"text": "ambient"},
                        activation=Activation.AUTO,
                    )
                )
            )
            await asyncio.sleep(0.05)
            self.assertEqual(provider.calls, 1)
            provider.gate.set()
            await running
            deferred = await asyncio.wait_for(deferred_task, timeout=1.0)
            await h.pipeline.wait_idle()
            self.assertTrue(deferred.accepted)
            self.assertEqual(deferred.reason, "deferred")
            self.assertIsNotNone(deferred.turn_result)
            self.assertEqual(provider.calls, 2)
            history = h.pipeline.get_role_history("blacksmith")
            self.assertIn(
                "你听到elder说：ambient",
                [entry.payload.get("text") for entry in history],
            )

    async def test_close_role_cancels_and_closes(self):
        """close_role：取消在途回合并关闭角色，记录流保持可查。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = RuntimeIntegrityGatedSpeak()
            h = await build_scenario(provider, save_dir=directory)
            closed = []
            h.events.on_event(RoleClosed, closed.append)
            running = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    message_role="user",
                )
            )
            await asyncio.sleep(0.05)
            await h.pipeline.close_role("blacksmith", "test", drain=False)
            self.assertIsNone(await running)
            self.assertIsNone(h.pipeline.get_role_view("blacksmith"))
            self.assertEqual([e.role_id for e in closed], ["blacksmith"])
            self.assertTrue(h.pipeline.get_role_records("blacksmith"))
            await h.pipeline.wait_idle()

    async def test_effect_waiting_during_close_is_rejected_after_lock(self):
        """关闭先禁用节点后，已通过入口预检的 effect 不得在获得锁后继续写入。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            node = h.pipeline.runtime.get_role_runtime("blacksmith")
            await node._lock.acquire()
            delivery = asyncio.create_task(
                h.pipeline.deliver_effect(
                    Effect("game", "blacksmith", "perceive", data={"text": "late"})
                )
            )
            await asyncio.sleep(0)
            closing = asyncio.create_task(h.pipeline.close_role("blacksmith", "race"))
            await asyncio.sleep(0)
            node._lock.release()
            receipt = await asyncio.wait_for(delivery, timeout=1)
            await asyncio.wait_for(closing, timeout=1)
            self.assertFalse(receipt.accepted)
            self.assertEqual(receipt.reason, "target_disabled")
            self.assertIsNone(h.pipeline.get_role_view("blacksmith"))

    async def test_response_parsed_observer_cannot_widen_commit_fence(self):
        """ResponseParsed 异步观察期间仍可取消，旧回合不得继续提交。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            entered = asyncio.Event()
            release = asyncio.Event()
            aborted = []

            async def block(event):
                """阻塞解析事实观察者，制造提交前取消窗口。"""
                entered.set()
                await release.wait()

            h.events.on_event(ResponseParsed, block)
            h.events.on_event(TurnAborted, aborted.append)
            running = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    message_role="user",
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            await h.pipeline.cancel_role("blacksmith")
            release.set()
            self.assertIsNone(await asyncio.wait_for(running, timeout=1.0))
            self.assertEqual(aborted[-1].reason, "canceled")
            self.assertEqual(
                [
                    entry.kind
                    for entry in h.pipeline.get_role_history("blacksmith")
                ],
                ["message"],
            )

    async def test_response_parsed_payload_is_isolated_from_output(self):
        """观察者修改ResponseParsed载荷不能改写最终输出或历史。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            completed = []

            def mutate(event):
                """尝试改写解析事实中的台词与动作。"""
                event.response.say = "mutated"
                event.response.actions.append({"type": "fake"})

            h.events.on_event(ResponseParsed, mutate)
            h.events.on_event(TurnCompleted, completed.append)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "first"},
                source_id="player",
                message_role="user",
            )
            self.assertEqual(result.response.say, "say1")
            self.assertEqual(result.response.actions, [])
            self.assertEqual(
                h.pipeline.get_role_history("blacksmith")[-1].payload["text"],
                "say1",
            )
            self.assertIn("total_ms", completed[0].result.metrics)
            self.assertEqual(completed[0].trigger.data, {"text": "first"})

    async def test_close_race_still_emits_postcommit_compensation(self):
        """活跃回合在关闭 drain 期间完成提交，必须发 close_postcommit 补偿。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            entered = asyncio.Event()
            release = asyncio.Event()
            compensations = []
            h.events.on_event(CompensationNeeded, compensations.append)

            async def block(event):
                """在提交前观察处阻塞，制造关闭 drain 与提交的竞态窗口。"""
                entered.set()
                await release.wait()

            h.events.on_event(ResponseParsed, block)
            running = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    message_role="user",
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            closing = asyncio.create_task(
                h.pipeline.close_role("blacksmith", "race")
            )
            await asyncio.sleep(0.05)
            release.set()
            result = await asyncio.wait_for(running, timeout=1.0)
            await asyncio.wait_for(closing, timeout=1.0)
            self.assertIsNotNone(result)
            self.assertEqual(
                [event.kind for event in compensations],
                ["close_postcommit"],
            )

    async def test_close_role_does_not_append_role_snapshot(self):
        """关闭只释放角色投影，不再追加独立历史快照。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            with patch.object(
                h.store,
                "append_many",
                side_effect=OSError("disk full"),
            ) as append_many:
                await h.pipeline.close_role("blacksmith", "close")
            append_many.assert_not_called()
            self.assertIsNone(h.pipeline.get_role_view("blacksmith"))
            self.assertNotIn(
                "blacksmith",
                h.pipeline.runtime.plugin_views.topology.members(),
            )

    async def test_role_patch_committed_patch_is_independent_snapshot(self):
        """提交事件中的 patch 是独立快照，观察者不能反向修改活角色历史。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)

            def mutate(event):
                """尝试修改事件 patch 的嵌套 payload。"""
                history_update = next(
                    update
                    for update in event.patch.updates
                    if update.field == "history"
                )
                history_update.value[-1].payload["text"] = "hacked"

            h.events.on_event(RolePatchCommitted, mutate)
            await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "first"},
                source_id="player",
                message_role="user",
            )
            self.assertEqual(
                h.pipeline.get_role_history("blacksmith")[-1].payload,
                {"text": "say1"},
            )

    async def test_open_role_is_idempotent(self):
        """重复打开同一角色不替换节点运行时，避免旧工作被遗弃。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            runtime = h.pipeline.runtime.get_role_runtime("blacksmith")
            self.assertIsNotNone(runtime)
            await h.pipeline.open_role(
                h.cards[0]
            )
            self.assertIs(
                h.pipeline.runtime.get_role_runtime("blacksmith"),
                runtime,
            )

    async def test_wait_idle_ignores_held_admission_tickets(self):
        """被插件持留的排队票不算忙，wait_idle 不应被它卡住。"""

        class HoldRule:
            """所有请求都持留，直到显式释放。"""

            def __init__(self) -> None:
                """初始化释放标记。"""
                self.release = False

            def order(self, tickets):
                """保持到达顺序。"""
                return list(tickets)

            def is_ready(self, ticket) -> bool:
                """释放前一律不可派发。"""
                return self.release

        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            api = h.pipeline.make_api()
            rule = HoldRule()
            api.register_scheduler_readiness(rule.is_ready)
            task = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "hold"},
                    source_id="player",
                    message_role="user",
                )
            )
            await asyncio.sleep(0.05)
            ticket = api.views.runtimes.get("blacksmith").current_ticket
            ticket.meta["hacked"] = True
            ticket.trigger.data["text"] = "hacked"
            queued = api.views.scheduler.queued_tickets("blacksmith")
            queued[0].trigger.data["text"] = "also hacked"
            await asyncio.wait_for(h.pipeline.wait_idle(), timeout=0.5)
            self.assertFalse(task.done())
            rule.release = True
            api.views.scheduler.wake()
            await task
            await h.pipeline.wait_idle()
            self.assertEqual(
                h.pipeline.get_role_history("blacksmith")[0].payload["text"],
                "hold",
            )
            api.close()

    async def test_unknown_effect_target_or_kind_is_rejected(self):
        """未知目标与未知 kind 都带明确原因拒绝，不执行效果。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            dropped = []
            rejected = []
            h.events.on_event(EffectDropped, dropped.append)
            h.events.on_event(EffectRejected, rejected.append)
            missing = await h.pipeline.deliver_effect(
                Effect("game", "ghost", "perceive")
            )
            self.assertFalse(missing.accepted)
            self.assertEqual(missing.reason, "unknown_target")
            self.assertEqual([e.reason for e in dropped], ["unknown_target"])
            unknown = await h.pipeline.deliver_effect(
                Effect("game", "blacksmith", "nope")
            )
            self.assertFalse(unknown.accepted)
            self.assertEqual(unknown.reason, "unknown_kind")
            self.assertEqual(rejected[-1].reason, "unknown_kind")


    async def test_output_failure_preserves_executed_prefix(self):
        """第二批动作失败时，已执行前缀进入结果、失败事件与补偿载荷。"""
        class PartialSpeak:
            """返回一句台词和一个动作。"""

            async def complete(self, request: LLMRequest) -> LLMResponse:
                """生成 say + emote 的模型响应。"""
                return LLMResponse(
                    text=json.dumps(
                        {"say": "hello", "actions": [{"type": "emote", "name": "wave"}]},
                        ensure_ascii=False,
                    )
                )

        class PartialOutput:
            """Say 成功，第二个动作失败。"""

            async def execute(self, role_id, action):
                """只执行台词，动作统一抛错。"""
                if isinstance(action, Say):
                    return ActionResult(True, handle="say:1")
                raise RuntimeError("second failed")

        class DummyGame:
            """最小游戏输入端口。"""

            def get_world_state(self):
                """返回空世界状态。"""
                return {}

            def get_role_view(self, role_id):
                """返回空角色视图。"""
                return GameView(role_id)

        with tempfile.TemporaryDirectory() as directory:
            builder = ContextBuilder()
            for contributor in dialogue_sources("世界"):
                builder.register(contributor)
            pipeline = Pipeline(
                llm_provider=PartialSpeak(),
                context_builder=builder,
                record_store=JsonRecordStore(Path(directory) / "records.jsonl"),
                game_input=DummyGame(),
                game_output=PartialOutput(),
            )
            stack = install_preset(pipeline, preset="minimal", actions=True)
            await pipeline.open_role(make_card("x"))
            failures = []
            compensations = []
            pipeline.events.on_event(OutputDispatchFailed, failures.append)
            pipeline.events.on_event(CompensationNeeded, compensations.append)
            result = await pipeline.perceive_role(
                "x",
                {"text": "hello"},
                source_id="player",
                message_role="user",
            )
            self.assertEqual(result.executed, [Say("hello")])
            self.assertEqual(failures[-1].executed, (Say("hello"),))
            self.assertEqual(failures[-1].failed_action, Emote("wave"))
            self.assertEqual(
                compensations[-1].payload["executed"], [Say("hello")]
            )
            self.assertEqual(compensations[-1].kind, "output_failed")
            self.assertEqual(
                compensations[-1].payload["failed_action"], Emote("wave")
            )
            stack.close()
            await pipeline.close()
            receipt = await pipeline.deliver_effect(
                Effect("game", "x", "perceive")
            )
            self.assertFalse(receipt.accepted)
            self.assertEqual(receipt.reason, "runtime_closed")


class EffectsCountingSpeak:
    """固定说一句话。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回台词。"""
        return LLMResponse(
            text=json.dumps({"say": "好", "actions": []}, ensure_ascii=False)
        )


class RuntimeEffectSpeak:
    """返回一条保留效果和一条应被路由丢弃的效果。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """生成不带台词的模型响应，避免触发传播。"""
        return LLMResponse(
            text=json.dumps(
                {
                    "say": None,
                    "actions": [],
                    "effects": [
                        {"kind": "ping", "target": "elder", "text": "keep"},
                        {"kind": "ping", "target": "elder", "text": "drop"},
                    ],
                },
                ensure_ascii=False,
            )
        )


class RuntimeThrowingEffectSpeak:
    """返回台词和一个会触发 handler 异常的效果。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """生成带危险效果的正常台词。"""
        return LLMResponse(
            text=json.dumps(
                {
                    "say": "已经提交",
                    "actions": [],
                    "effects": [
                        {"kind": "boom", "target": "elder"}
                    ],
                },
                ensure_ascii=False,
            )
        )


class EffectRuntimeTest(unittest.IsolatedAsyncioTestCase):
    """核心 kind 与路由中间件。"""


    async def test_precommit_policy_transforms_response(self):
        """提交前策略可改写尚未写入历史的响应。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(EffectsCountingSpeak(), save_dir=directory)

            def rewrite(turn):
                """替换模型台词，并同步改写 RolePatch 与 StepCommands。"""
                product = replace(
                    turn.product,
                    role_patch=RolePatch(
                        updates=(
                            RoleUpdate("history",
                                HistoryEntry(
                                    "speech",
                                    {"text": "提交前改写"},
                                    source_id=turn.role_id,
                                    relation="self",
                                )
                            ),
                        )
                    ),
                    commands=StepCommands(say="提交前改写"),
                )
                return replace(turn, product=product)

            h.stack.api.register_precommit_policy(rewrite)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好"},
                source_id="player",
                message_role="user",
            )
            self.assertEqual(result.response.say, "提交前改写")
            self.assertEqual(
                h.pipeline.get_role_history("blacksmith")[-1].payload["text"],
                "提交前改写",
            )

    async def test_precommit_rejection_aborts_without_commit(self):
        """提交前拒绝不写台词，并发出回合中止事实。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(EffectsCountingSpeak(), save_dir=directory)
            aborted = []
            h.events.on_event(TurnAborted, aborted.append)
            h.stack.api.register_precommit_policy(lambda turn: None)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好"},
                source_id="player",
                message_role="user",
            )
            self.assertIsNone(result)
            self.assertEqual(
                [
                    entry.payload.get("text")
                    for entry in h.pipeline.get_role_history("blacksmith")
                    if entry.kind == "speech"
                ],
                [],
            )
            self.assertEqual(aborted[-1].reason, "precommit_rejected")

    async def test_card_update_effect_applies_whitelist(self):
        """update_card 由默认插件处理；生效字段经 EffectApplied.detail 观测。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(EffectsCountingSpeak(), save_dir=directory)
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
            h = await build_scenario(RuntimeEffectSpeak(), save_dir=directory)
            api = h.pipeline.make_api()

            async def handle_ping(node, effect):
                """异步记录已送达的 ping 效果。"""
                await asyncio.sleep(0)
                seen.append(effect)
                return EffectResult(False, "ok")

            seen = []
            delivered = []

            def drop(effect):
                """丢弃指定文本的效果。"""
                return None if effect.data.get("text") == "drop" else effect

            api.register_effect("ping", handle_ping, declarable=True)
            api.register_route_middleware(drop)
            h.events.on_event(EffectDelivered, delivered.append)
            result = await h.pipeline.perceive_role(
                "blacksmith", {"text": "start"}, message_role="user"
            )
            self.assertIsNotNone(result)
            self.assertEqual(
                [effect.data["text"] for effect in result.effects], ["keep"]
            )
            self.assertEqual(result.metrics["effect_count"], 1)
            self.assertEqual(result.metrics["effect_attempted"], 2)
            self.assertEqual(result.metrics["effect_dropped"], 1)
            self.assertEqual(seen[0].meta["origin_turn_id"], result.turn_id)
            self.assertEqual(delivered[-1].turn_id, result.turn_id)

    async def test_plugin_failures_do_not_interrupt_committed_turn(self):
        """效果 handler 或路由异常只拒绝该效果，不阻断已提交回合。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(RuntimeThrowingEffectSpeak(), save_dir=directory)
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
                message_role="user",
            )
            self.assertIsNotNone(result)
            self.assertEqual(result.response.say, "已经提交")
            self.assertEqual(result.effects, [])
            self.assertEqual(result.metrics["effect_dropped"], 1)
            self.assertEqual(rejected[-1].reason, "handler_error")
            messages = [
                record.data["entry"]
                for record in h.pipeline.get_role_records("blacksmith")
                if record.kind == "msg_append"
            ]
            self.assertEqual(messages[-1]["payload"], {"text": "已经提交"})
            self.assertTrue(
                any(
                    action.text == "已经提交"
                    for _, action in h.game.received
                )
            )
            api.close()

        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(RuntimeThrowingEffectSpeak(), save_dir=directory)
            api = h.pipeline.make_api()
            dropped = []
            h.events.on_event(EffectDropped, dropped.append)

            def explode_route(effect):
                """只让模型效果经过会失败的路由策略。"""
                if effect.kind == "boom":
                    raise RuntimeError("route boom")
                return effect

            api.register_effect(
                "boom", lambda node, effect: EffectResult(False, "ok"), declarable=True
            )
            api.register_route_middleware(explode_route)
            result = await h.pipeline.perceive_role(
                "blacksmith", {"text": "start"}, message_role="user"
            )
            self.assertIsNotNone(result)
            self.assertEqual(result.response.say, "已经提交")
            self.assertEqual(result.metrics["effect_dropped"], 1)
            self.assertEqual(dropped[-1].reason, "route_middleware_error")
            api.close()





def _admission_ticket(seq: int, role_id: str = "a", meta: dict | None = None):
    """构造一条最小回合请求。"""
    return AdmissionTicket(
        token=TurnToken(f"{role_id}:{seq}", role_id, seq, 0),
        trigger=Effect("test", role_id, "perceive"),
        meta=dict(meta or {}),
    )


class _GatedExecutor:
    """记录启动顺序并在闸门处等待的执行器。"""

    def __init__(self, name: str, started: list[str]) -> None:
        """保存名字与启动记录表。"""
        self.name = name
        self.started = started
        self.gate = asyncio.Event()

    async def __call__(self, ticket):
        """记录启动后等待放行。"""
        self.started.append(self.name)
        await self.gate.wait()
        return None


class SchedulerTest(unittest.IsolatedAsyncioTestCase):
    """调度器行为。"""

    async def test_fifo_and_concurrency_limit(self):
        """并发上限 N；第 N+1 个等槽位释放后按到达顺序进入。"""
        scheduler = Scheduler(EventStream(), max_concurrent_turns=2)
        started: list[str] = []
        executors = {
            name: _GatedExecutor(name, started) for name in ("a", "b", "c")
        }
        tasks = []
        for index, name in enumerate(("a", "b", "c")):
            ticket = _admission_ticket(index, role_id=name)
            tasks.append(
                asyncio.create_task(
                    scheduler.schedule(ticket, executor=executors[name])
                )
            )
        await asyncio.sleep(0.05)
        self.assertEqual(started, ["a", "b"])
        executors["a"].gate.set()
        await asyncio.sleep(0.05)
        self.assertEqual(started, ["a", "b", "c"])
        executors["b"].gate.set()
        executors["c"].gate.set()
        await asyncio.gather(*tasks)
        await scheduler.close()

    async def test_base_rule_and_plugin_rule_compose(self):
        """多角色基础规则保留优先级，插件规则只叠加就绪条件。"""
        causal = CausalPolicy()
        scheduling = CompositeRule(
            orders=(PriorityRule().order,),
            readiness=(causal.is_ready,),
        )
        scheduler = Scheduler(
            EventStream(), max_concurrent_turns=1, base_rule=scheduling
        )

        class AllowAll:
            """保持顺序且全部就绪的插件规则。"""

            def order(self, tickets):
                """保持当前顺序。"""
                return list(tickets)

            def is_ready(self, ticket):
                """始终就绪。"""
                return True

        scheduler.set_rule(AllowAll())
        started: list[str] = []
        first = _GatedExecutor("a", started)
        second = _GatedExecutor("b", started)
        third = _GatedExecutor("c", started)
        first_task = asyncio.create_task(
            scheduler.schedule(_admission_ticket(0, "a"), executor=first)
        )
        await asyncio.sleep(0.02)
        task_b = asyncio.create_task(
            scheduler.schedule(
                _admission_ticket(1, "b", {"priority": 1}), executor=second
            )
        )
        task_c = asyncio.create_task(
            scheduler.schedule(
                _admission_ticket(2, "c", {"priority": 9}), executor=third
            )
        )
        await asyncio.sleep(0.02)
        first.gate.set()
        await asyncio.sleep(0.05)
        self.assertEqual(started[:2], ["a", "c"])
        third.gate.set()
        await asyncio.sleep(0.02)
        self.assertEqual(started, ["a", "c", "b"])
        second.gate.set()
        await asyncio.gather(first_task, task_b, task_c)

    async def test_causal_dependency_releases_on_turn_completion(self):
        """依赖在整回合完成后才满足；部分提交不放行，中止撤销完成标记。"""
        events = EventStream()
        policy = CausalPolicy()
        scheduler = Scheduler(events, max_concurrent_turns=1)
        policy.attach(scheduler, events)
        ticket = _admission_ticket(0, "b", {"depends_on": "a:1"})
        trigger = Effect("", "a", "perceive")
        self.assertFalse(policy.is_ready(ticket))
        await events.emit(
            RolePatchCommitted(
                role_id="a",
                turn_id="a:1",
                patch=RolePatch(),
                trigger=trigger,
                partial="interrupted",
            )
        )
        self.assertFalse(policy.is_ready(ticket))
        await events.emit(
            TurnCompleted(
                role_id="a",
                result=SimpleNamespace(turn_id="a:1"),
                trigger=trigger,
            )
        )
        self.assertTrue(policy.is_ready(ticket))
        await events.emit(
            TurnAborted(role_id="a", turn_id="a:1", phase=TurnPhase.READY)
        )
        self.assertFalse(policy.is_ready(ticket))
        policy.detach()
        await scheduler.close()
        await scheduler.close()



    async def test_order_and_readiness_compose(self):
        """高优先级但未就绪的请求不会阻塞已就绪请求。"""
        scheduler = Scheduler(EventStream(), max_concurrent_turns=1)
        ready = {"b:1"}
        rule = CompositeRule(
            orders=[
                lambda tickets: sorted(
                    tickets,
                    key=lambda ticket: -int(
                        ticket.meta.get("priority", 0)
                    ),
                )
            ],
            readiness=[
                lambda ticket: ticket.token.turn_id in ready
            ],
        )
        scheduler.set_rule(rule)
        started: list[str] = []
        high = _GatedExecutor("a", started)
        low = _GatedExecutor("b", started)
        high_task = asyncio.create_task(
            scheduler.schedule(
                _admission_ticket(0, "a", {"priority": 10}), executor=high
            )
        )
        low_task = asyncio.create_task(
            scheduler.schedule(
                _admission_ticket(1, "b", {"priority": 0}), executor=low
            )
        )
        await asyncio.sleep(0.05)
        self.assertEqual(started, ["b"])
        ready.add("a:0")
        scheduler.wake()
        low.gate.set()
        await asyncio.sleep(0.05)
        self.assertEqual(started, ["b", "a"])
        high.gate.set()
        await asyncio.gather(high_task, low_task)
        await scheduler.close()

    async def test_canceled_schedule_waiter_does_not_execute_queued_ticket(self):
        """调用方取消 schedule 只撤销排队票，不能在未来槽位空闲时幽灵执行。"""
        scheduler = Scheduler(EventStream(), max_concurrent_turns=1)
        started: list[str] = []
        first = _GatedExecutor("first", started)
        second = _GatedExecutor("second", started)
        first_task = asyncio.create_task(
            scheduler.schedule(_admission_ticket(0, "first"), executor=first)
        )
        await asyncio.sleep(0.01)
        second_task = asyncio.create_task(
            scheduler.schedule(_admission_ticket(1, "second"), executor=second)
        )
        await asyncio.sleep(0.01)
        second_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await second_task
        first.gate.set()
        await first_task
        await asyncio.sleep(0.01)
        self.assertEqual(started, ["first"])
        self.assertEqual(scheduler.snapshot()["queued"], [])
        await scheduler.close()
        with self.assertRaises(RuntimeError):
            await scheduler.schedule(
                _admission_ticket(2, "closed"), executor=second
            )

    async def test_faulty_base_rule_falls_back_and_holds_only_bad_ticket(self):
        """非法排序回退 FIFO，就绪异常只持留当前票而不阻塞其它票。"""
        class FaultyRule:
            """排序结果非法，并对指定角色抛出就绪异常。"""

            fail = True

            def order(self, tickets):
                """返回缺少全部票的非法顺序。"""
                return []

            def is_ready(self, ticket):
                """故障期间拒绝 bad 角色。"""
                if ticket.role_id == "bad" and self.fail:
                    raise RuntimeError("readiness failed")
                return True

        scheduler = Scheduler(
            EventStream(), max_concurrent_turns=1, base_rule=FaultyRule()
        )
        started: list[str] = []
        bad = _GatedExecutor("bad", started)
        good = _GatedExecutor("good", started)
        bad_task = asyncio.create_task(
            scheduler.schedule(_admission_ticket(0, "bad"), executor=bad)
        )
        good_task = asyncio.create_task(
            scheduler.schedule(_admission_ticket(1, "good"), executor=good)
        )
        with self.assertLogs("conversation.scheduler.scheduler", level="ERROR"):
            await asyncio.sleep(0.02)
            self.assertEqual(started, ["good"])
            scheduler.rule.fail = False
            good.gate.set()
            scheduler.wake()
            await asyncio.sleep(0.02)
            self.assertEqual(started, ["good", "bad"])
        bad.gate.set()
        await asyncio.gather(bad_task, good_task)
        await scheduler.close()

    async def test_cancel_queued_resolves_none(self):
        """取消排队请求：从队列移除且回执以 None 结束。"""
        scheduler = Scheduler(EventStream(), max_concurrent_turns=1)
        started: list[str] = []
        first = _GatedExecutor("a", started)
        first_task = asyncio.create_task(
            scheduler.schedule(_admission_ticket(0, "a"), executor=first)
        )
        await asyncio.sleep(0.02)
        second = _GatedExecutor("b", started)
        second_task = asyncio.create_task(
            scheduler.schedule(_admission_ticket(1, "b"), executor=second)
        )
        await asyncio.sleep(0.02)
        canceled = scheduler.cancel_queued("b")
        self.assertEqual(canceled, ["b:1"])
        self.assertIsNone(await second_task)
        first.gate.set()
        await first_task
        await scheduler.close()

    async def test_bounded_queue_discard_rejects_new_ticket(self):
        """discard 策略在排队满时直接拒绝新票并记录丢弃数。"""
        scheduler = Scheduler(
            EventStream(),
            max_concurrent_turns=1,
            max_queued=1,
            queue_policy="discard",
        )
        started: list[str] = []
        first = _GatedExecutor("a", started)
        first_task = asyncio.create_task(
            scheduler.schedule(_admission_ticket(0, "a"), executor=first)
        )
        await asyncio.sleep(0.02)
        second = _GatedExecutor("b", started)
        second_task = asyncio.create_task(
            scheduler.schedule(_admission_ticket(1, "b"), executor=second)
        )
        await asyncio.sleep(0.02)
        with self.assertRaises(QueueFullError) as raised:
            await scheduler.schedule(
                _admission_ticket(2, "c"), executor=_GatedExecutor("c", started)
            )
        self.assertEqual(raised.exception.reason, "queue_full")
        self.assertEqual(scheduler.snapshot()["queue_dropped"], 1)
        first.gate.set()
        await first_task
        await asyncio.sleep(0.02)
        second.gate.set()
        await second_task
        await scheduler.close()

    async def test_bounded_queue_stall_waits_for_capacity(self):
        """stall 策略等待队列腾位，不丢弃新票。"""
        scheduler = Scheduler(
            EventStream(),
            max_concurrent_turns=1,
            max_queued=1,
            queue_policy="stall",
        )
        started: list[str] = []
        first = _GatedExecutor("a", started)
        first_task = asyncio.create_task(
            scheduler.schedule(_admission_ticket(0, "a"), executor=first)
        )
        await asyncio.sleep(0.02)
        second = _GatedExecutor("b", started)
        second_task = asyncio.create_task(
            scheduler.schedule(_admission_ticket(1, "b"), executor=second)
        )
        await asyncio.sleep(0.02)
        third = _GatedExecutor("c", started)
        third_task = asyncio.create_task(
            scheduler.schedule(_admission_ticket(2, "c"), executor=third)
        )
        await asyncio.sleep(0.02)
        self.assertFalse(third_task.done())
        first.gate.set()
        await first_task
        await asyncio.sleep(0.02)
        self.assertEqual(started, ["a", "b"])
        second.gate.set()
        await second_task
        await asyncio.sleep(0.02)
        self.assertEqual(started, ["a", "b", "c"])
        third.gate.set()
        await third_task
        await scheduler.close()


class _StreamingProvider:
    """按给定块返回 JSON 台词，并保留完整响应。"""

    def __init__(self, payload: str, chunks: list[str]) -> None:
        """保存完整载荷与分块文本。"""
        self.payload = payload
        self.chunks = chunks

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """流式测试不应退回完整请求。"""
        raise AssertionError("complete should not be used")

    async def stream(self, request: LLMRequest):
        """逐块产出文本，最后返回完整响应。"""
        for chunk in self.chunks:
            yield LLMStreamChunk(text=chunk)
        yield LLMStreamChunk(response=LLMResponse(text=self.payload))


class _TwoSegmentStreamProvider:
    """第一段流式、第二段只返回续写的 provider。"""

    def __init__(self) -> None:
        """初始化请求计数与首段闸门。"""
        self.calls = 0
        self.gate = asyncio.Event()

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """流式测试不应退回完整请求。"""
        raise AssertionError("complete should not be used")

    async def stream(self, request: LLMRequest):
        """第一段流式输出 half，第二段作为新 step 返回续写。"""
        self.calls += 1
        if self.calls == 1:
            yield LLMStreamChunk(text='{"say": "half')
            await self.gate.wait()
            yield LLMStreamChunk(text='", "actions": []}')
            yield LLMStreamChunk(
                response=LLMResponse(
                    text='{"say": "half", "actions": []}'
                )
            )
        else:
            yield LLMStreamChunk(
                response=LLMResponse(
                    text='{"say": " and more", "actions": []}'
                )
            )


class _ToolActionOrderProvider:
    """第一轮流式返回 say + action + tool，第二轮流式返回最终台词。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """流式测试不应退回完整请求。"""
        raise AssertionError("complete should not be used")

    async def stream(self, request: LLMRequest):
        """按轮产出完整文本。"""
        self.calls += 1
        if self.calls == 1:
            payload = (
                '{"say": "checking", "actions": '
                '[{"type": "emote", "name": "wave"}], "tools": '
                '[{"name": "ping", "arguments": {}}]}'
            )
        else:
            payload = '{"say": "done", "actions": []}'
        yield LLMStreamChunk(text=payload)
        yield LLMStreamChunk(response=LLMResponse(text=payload))


class _BlockingToolProvider:
    """第一轮流式返回工具调用，工具执行后被测试取消。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """流式测试不应退回完整请求。"""
        raise AssertionError("complete should not be used")

    async def stream(self, request: LLMRequest):
        """第一轮返回带 say 的工具调用。"""
        self.calls += 1
        payload = (
            '{"say": "checking", "actions": [], "tools": '
            '[{"name": "ping", "arguments": {}}]}'
        )
        yield LLMStreamChunk(text=payload)
        yield LLMStreamChunk(response=LLMResponse(text=payload))


class _UsageToolProvider:
    """返回带 usage 的工具轮；工具执行由测试阻塞或取消。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回带 say 的工具调用与固定用量。"""
        self.calls += 1
        return LLMResponse(
            text=json.dumps(
                {
                    "say": "checking",
                    "actions": [],
                    "tools": [{"name": "ping", "arguments": {}}],
                }
            ),
            usage={
                "prompt_tokens": 5,
                "completion_tokens": 3,
                "total_tokens": 8,
            },
        )


class _HangingProvider:
    """第一次请求永久阻塞，用于整回合超时测试。"""

    def __init__(self) -> None:
        """创建已开始信号。"""
        self.started = asyncio.Event()

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """告知已开始后永久等待取消。"""
        self.started.set()
        await asyncio.Event().wait()


class _ToolRoundStreamProvider:
    """第一轮流式返回工具调用与中间文本，第二轮流式返回最终台词。"""

    def __init__(self) -> None:
        """初始化调用计数与两轮载荷。"""
        self.calls = 0
        self.intermediate = (
            '{"say": "intermediate", "actions": [], "tools": '
            '[{"name": "ping", "arguments": {}}]}'
        )
        self.final = '{"say": "final answer", "actions": []}'

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """流式测试不应退回完整请求。"""
        raise AssertionError("complete should not be used")

    async def stream(self, request: LLMRequest):
        """逐轮产出文本与完整响应。"""
        self.calls += 1
        payload = self.intermediate if self.calls == 1 else self.final
        yield LLMStreamChunk(text=payload)
        yield LLMStreamChunk(response=LLMResponse(text=payload))


class _TwoToolRoundStreamProvider:
    """连续执行两轮工具调用，再返回最终台词。"""

    def __init__(self) -> None:
        """初始化调用计数与请求快照。"""
        self.calls = 0
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """流式测试不应退回完整请求。"""
        raise AssertionError("complete should not be used")

    async def stream(self, request: LLMRequest):
        """按轮返回原生工具调用或最终响应。"""
        self.calls += 1
        self.requests.append(request)
        if self.calls == 1:
            response = LLMResponse(
                text="",
                tool_calls=[ToolCall("call:1", "ping", {})],
            )
        elif self.calls == 2:
            response = LLMResponse(
                text="",
                tool_calls=[ToolCall("call:2", "ping", {})],
            )
        else:
            response = LLMResponse(
                text='{"say": "done", "actions": []}'
            )
        yield LLMStreamChunk(response=response)


class _StaleStreamProvider:
    """流出一段 say + action，等待测试推进世界版本。"""

    def __init__(self) -> None:
        """创建放行闸门。"""
        self.gate = asyncio.Event()

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """流式测试不应退回完整请求。"""
        raise AssertionError("complete should not be used")

    async def stream(self, request: LLMRequest):
        """先流出台词开头，等闸门后返回完整响应。"""
        yield LLMStreamChunk(text='{"say": "stale"')
        await self.gate.wait()
        payload = (
            '{"say": "stale", "actions": '
            '[{"type": "emote", "name": "wave"}]}'
        )
        yield LLMStreamChunk(text='", "actions": [{"type": "emote", "name": "wave"}]}')
        yield LLMStreamChunk(response=LLMResponse(text=payload))


class _HangingStreamProvider:
    """说出一段台词后挂起，供取消路径测试。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """流式测试不应退回完整请求。"""
        raise AssertionError("complete should not be used")

    async def stream(self, request: LLMRequest):
        """先产出台词开头，再无限等待取消。"""
        yield LLMStreamChunk(text='{"say": "half')
        await asyncio.Event().wait()
        yield LLMStreamChunk(response=LLMResponse(text='{"say": "half"}'))


class _StreamingGame:
    """记录流式台词与普通动作的测试游戏端口。"""

    def __init__(self) -> None:
        """初始化分片、动作与首片信号。"""
        self.fragments: list[str] = []
        self.executed: list = []
        self.first_fragment = asyncio.Event()

    def get_world_state(self) -> dict:
        """返回空世界状态。"""
        return {}

    def get_role_view(self, role_id: str) -> GameView:
        """返回空角色视图。"""
        return GameView(role_id)

    async def execute(self, role_id: str, action):
        """记录并接受普通动作。"""
        self.executed.append(action)
        return ActionResult(True)

    async def stream_say(
        self, role_id: str, text: str, turn_id: str = ""
    ) -> ActionResult:
        """记录台词分片并发出首片信号。"""
        self.fragments.append(text)
        self.first_fragment.set()
        return ActionResult(True)


class _OrderingGame(_StreamingGame):
    """记录动作执行顺序的流式游戏端口。"""

    def __init__(self) -> None:
        """初始化父类状态与顺序表。"""
        super().__init__()
        self.order: list[str] = []

    async def execute(self, role_id: str, action):
        """记录动作类型后交给父类。"""
        self.order.append(type(action).__name__)
        return await super().execute(role_id, action)


class _BlockingDispatchGame(_StreamingGame):
    """在最终输出 dispatch 中阻塞，供 step 取消围栏测试。"""

    def __init__(self) -> None:
        """初始化父类状态与 dispatch 开始信号。"""
        super().__init__()
        self.dispatch_started = asyncio.Event()

    async def execute(self, role_id: str, action):
        """发出开始信号后永久等待取消。"""
        self.dispatch_started.set()
        await asyncio.Event().wait()


class _RevisionGame(_StreamingGame):
    """带可变世界版本的流式游戏端口。"""

    def __init__(self) -> None:
        """初始化父类状态与版本。"""
        super().__init__()
        self.revision = 0

    def get_role_view(self, role_id: str) -> GameView:
        """返回当前版本的视图。"""
        return GameView(role_id, {}, revision=self.revision)


class _EmptyOutputProvider:
    """返回空 say 与空动作。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回空输出信封。"""
        return LLMResponse(text='{"say": null, "actions": []}')


class _ActionOnlyProvider:
    """只返回一个动作。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回纯动作信封。"""
        return LLMResponse(
            text='{"say": null, "actions": '
            '[{"type": "emote", "name": "wave"}]}'
        )


class OutputDeliveryTest(unittest.IsolatedAsyncioTestCase):
    """空输出跳过与纯动作输出的直接断言。"""

    def _build(self, provider):
        """装配带默认动作注册的最小管线。"""
        game = _StreamingGame()
        pipeline = Pipeline(
            llm_provider=provider,
            context_builder=ContextBuilder(),
            record_store=MemoryRecordStore(),
            game_input=game,
            game_output=game,
        )
        install_preset(pipeline, preset="minimal", actions=True)
        return pipeline, game

    async def test_empty_output_is_skipped_but_turn_completes(self):
        """空 say + 空动作跳过交付，但回合仍完成。"""
        pipeline, game = self._build(_EmptyOutputProvider())
        await pipeline.open_role(make_card("npc"))
        skipped = []
        completed = []
        pipeline.events.on_event(OutputSkipped, skipped.append)
        pipeline.events.on_event(TurnCompleted, completed.append)
        result = await pipeline.perceive_role(
            "npc", {"text": "hi"}, source_id="player", message_role="user"
        )
        self.assertIsNotNone(result)
        self.assertEqual(len(skipped), 1)
        self.assertEqual(len(completed), 1)
        self.assertEqual(result.executed, [])
        self.assertEqual(game.executed, [])
        self.assertFalse(result.response.say)
        await pipeline.close()

    async def test_action_only_output_does_not_execute_say(self):
        """只有动作时只执行动作，不额外产生 Say。"""
        pipeline, game = self._build(_ActionOnlyProvider())
        await pipeline.open_role(make_card("npc"))
        result = await pipeline.perceive_role(
            "npc", {"text": "hi"}, source_id="player", message_role="user"
        )
        self.assertEqual([type(action) for action in result.executed], [Emote])
        self.assertEqual(
            [(type(action), getattr(action, "name", ""))
             for action in game.executed],
            [(Emote, "wave")],
        )
        self.assertFalse(result.response.say)
        await pipeline.close()


class StreamingOutputTest(unittest.IsolatedAsyncioTestCase):
    """流式输出：提交前投影、最终去重与中断最小提交。"""

    def _build(
        self,
        provider,
        game: _StreamingGame,
        *,
        tools=None,
        processing_timeout_seconds: float | None = None,
    ) -> Pipeline:
        """装配最小流式管线。"""
        builder = ContextBuilder()
        for contributor in dialogue_sources("世界"):
            builder.register(contributor)
        pipeline = Pipeline(
            llm_provider=provider,
            context_builder=builder,
            record_store=MemoryRecordStore(),
            game_input=game,
            game_output=game,
            stream_say=True,
            tool_gateway=tools,
            processing_timeout_seconds=processing_timeout_seconds,
        )
        install_preset(pipeline, preset="minimal", actions=True)
        return pipeline

    async def test_streamed_say_is_delivered_once_before_commit(self):
        """分片台词先到游戏，最终输出不再重复执行完整 Say。"""
        payload = '{"say": "hello", "actions": []}'
        game = _StreamingGame()
        pipeline = self._build(
            _StreamingProvider(payload, ['{"say": "he', 'llo", "actions": []}']),
            game,
        )
        await pipeline.open_role(make_card("npc"))
        result = await pipeline.perceive_role(
            "npc", {"text": "hi"}, source_id="player", message_role="user"
        )
        self.assertEqual("".join(game.fragments), "hello")
        self.assertEqual(game.executed, [])
        self.assertEqual(result.response.say, "hello")
        self.assertEqual(
            [type(action) for action in result.executed], [Say]
        )
        history = pipeline.get_role_history("npc") or ()
        self.assertEqual(history[-1].payload, {"text": "hello"})
        await pipeline.close()

    async def test_propagated_speech_keeps_streamed_parts_together(self):
        """流式前缀与最终后缀传播到下游时必须还原为同一句台词。"""
        payload = '{"say": "hello", "actions": []}'
        game = _StreamingGame()
        # standard 预设启用 speech 传播；这里把流式输出与图传播放在同一条链路。
        pipeline = Pipeline(
            llm_provider=_StreamingProvider(payload, ['{"say": "he']),
            context_builder=ContextBuilder(),
            record_store=MemoryRecordStore(),
            game_input=game,
            game_output=game,
            stream_say=True,
        )
        install_preset(pipeline, preset="standard")
        await pipeline.open_role(make_card("a"))
        await pipeline.open_role(make_card("b"))
        await pipeline.update_edge("a", "b", {})
        pipeline.set_role_activation_strategy(
            "b", lambda context: ActivationDecision(False, "test_deny")
        )
        await pipeline.perceive_role(
            "a", {"text": "hi"}, source_id="player", message_role="user"
        )
        await pipeline.wait_idle()
        history = pipeline.get_role_history("b") or ()
        speech = [
            entry.payload.get("text")
            for entry in history
            if entry.kind == "speech"
        ]
        self.assertEqual(len(speech), 1)
        self.assertTrue(speech[0].endswith("hello"), speech)
        self.assertNotIn("he\nllo", speech[0])
        await pipeline.close()

    async def test_timeout_during_dispatch_does_not_duplicate_committed_say(self):
        """dispatch 中超时：已提交 step 的台词只保留一次。"""
        game = _BlockingDispatchGame()
        payload = (
            '{"say": "hello", "actions": '
            '[{"type": "emote", "name": "wave"}]}'
        )
        pipeline = self._build(
            _StreamingProvider(
                payload,
                [
                    '{"say": "he',
                    'llo", "actions": [{"type": "emote", "name": "wave"}]}',
                ],
            ),
            game,
            processing_timeout_seconds=0.3,
        )
        compensations = []
        pipeline.events.on_event(CompensationNeeded, compensations.append)
        await pipeline.open_role(make_card("npc"))
        task = asyncio.create_task(
            pipeline.perceive_role(
                "npc", {"text": "hi"}, source_id="player", message_role="user"
            )
        )
        await asyncio.wait_for(game.dispatch_started.wait(), timeout=2)
        self.assertIsNone(await asyncio.wait_for(task, timeout=2))
        history = pipeline.get_role_history("npc") or ()
        self.assertEqual(
            [
                entry.payload
                for entry in history
                if entry.kind == "speech"
            ],
            [{"text": "hello"}],
        )
        aborted = [
            record.data
            for record in pipeline.records.read()
            if record.kind == "turn_aborted"
        ]
        self.assertEqual(aborted[-1]["steps_committed"], 1)
        self.assertEqual(
            [event.kind for event in compensations],
            ["committed_step_undelivered"],
        )
        await pipeline.close()

    async def test_timeout_after_commit_emits_undelivered_compensation(self):
        """提交点之后被超时打断时，已提交但未交付的 step 必须可补偿。"""
        game = _StreamingGame()
        pipeline = Pipeline(
            llm_provider=CountingSpeak(),
            context_builder=ContextBuilder(),
            record_store=MemoryRecordStore(),
            game_input=game,
            game_output=game,
            processing_timeout_seconds=0.2,
        )
        install_preset(pipeline, preset="minimal", actions=True)
        entered = asyncio.Event()
        compensations = []
        pipeline.events.on_event(CompensationNeeded, compensations.append)

        async def block(event):
            """阻塞在提交事实观察处，等待回合总预算超时。"""
            entered.set()
            await asyncio.Event().wait()

        pipeline.events.on_event(RolePatchCommitted, block)
        await pipeline.open_role(make_card("npc"))
        task = asyncio.create_task(
            pipeline.perceive_role(
                "npc", {"text": "hi"}, source_id="player", message_role="user"
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        self.assertIsNone(await asyncio.wait_for(task, timeout=2.0))
        self.assertEqual(
            [event.kind for event in compensations],
            ["committed_step_undelivered"],
        )
        self.assertIsNotNone(compensations[0].payload.get("say"))
        await pipeline.close()

    async def test_tool_round_say_is_committed_before_final_answer(self):
        """工具轮的 say 也作为 step 流出并提交，最终回答成为下一步。"""
        game = _StreamingGame()
        tools = ToolRegistry()
        tools.register(
            "ping",
            lambda call, role_id: ToolResult(
                call.call_id, True, {"pong": True}
            ),
            schema={"type": "object", "properties": {}},
        )
        provider = _ToolRoundStreamProvider()
        pipeline = self._build(provider, game, tools=tools)
        await pipeline.open_role(
            make_card("npc"),
            configs={"tool": {"allowed": ["ping"], "max_rounds": 2}},
        )
        result = await pipeline.perceive_role(
            "npc", {"text": "hi"}, source_id="player", message_role="user"
        )
        self.assertEqual(provider.calls, 2)
        self.assertEqual(
            "".join(game.fragments), "intermediatefinal answer"
        )
        self.assertEqual(result.response.say, "final answer")
        self.assertEqual(len(result.steps), 2)
        self.assertEqual(
            [step.response.say for step in result.steps],
            ["intermediate", "final answer"],
        )
        self.assertEqual(
            [type(action) for action in result.executed], [Say, Say]
        )
        history = pipeline.get_role_history("npc") or ()
        self.assertEqual(
            [entry.kind for entry in history[-3:]],
            ["speech", "tool_result", "speech"],
        )
        self.assertEqual(
            [entry.payload for entry in history[-3:] if entry.kind == "speech"],
            [{"text": "intermediate"}, {"text": "final answer"}],
        )
        self.assertEqual(history[-2].payload["tool"], "ping")
        await pipeline.close()

    async def test_tool_exchange_buffer_survives_failed_history_commit(self):
        """工具交换历史提交失败后保留缓冲，回合收尾可再次落盘。"""
        game = _StreamingGame()
        tools = ToolRegistry()
        tools.register(
            "ping",
            lambda call, role_id: ToolResult(
                call.call_id, True, {"pong": True}
            ),
            schema={"type": "object", "properties": {}},
        )
        pipeline = self._build(
            _ToolRoundStreamProvider(), game, tools=tools
        )
        await pipeline.open_role(
            make_card("npc"),
            configs={"tool": {"allowed": ["ping"], "max_rounds": 2}},
        )
        original = pipeline.roles.apply
        failed = {"done": False}

        def flaky_apply(role_id, role_patch, *, writer):
            """首次工具结果历史提交失败，其余写入正常。"""
            entries = role_patch.history_entries()
            if not failed["done"] and any(
                entry.kind == "tool_result" for entry in entries
            ):
                failed["done"] = True
                raise RuntimeError("record boom")
            return original(role_id, role_patch, writer=writer)

        with patch.object(
            pipeline.roles, "apply", side_effect=flaky_apply
        ):
            await pipeline.perceive_role(
                "npc", {"text": "hi"}, source_id="player", message_role="user"
            )
        self.assertTrue(failed["done"])
        history = pipeline.get_role_history("npc") or ()
        kinds = [entry.kind for entry in history]
        self.assertEqual(kinds.count("speech"), 2)
        # 失败重试发生在下一步提交之后时，工具结果仍必须保留。
        self.assertEqual(kinds.count("tool_result"), 1)
        await pipeline.close()

    async def test_committed_tool_results_do_not_repeat_in_transcript(self):
        """已写入历史的工具结果不再由 transcript 重复带入下一请求。"""
        game = _StreamingGame()
        tools = ToolRegistry()
        tools.register(
            "ping",
            lambda call, role_id: ToolResult(
                call.call_id, True, {"pong": call.call_id}
            ),
            schema={"type": "object", "properties": {}},
        )
        provider = _TwoToolRoundStreamProvider()
        pipeline = self._build(provider, game, tools=tools)
        await pipeline.open_role(
            make_card("npc"),
            configs={"tool": {"allowed": ["ping"], "max_rounds": 3}},
        )
        result = await pipeline.perceive_role(
            "npc", {"text": "hi"}, source_id="player", message_role="user"
        )
        self.assertEqual(result.response.say, "done")
        self.assertEqual(provider.calls, 3)
        tool_messages = [
            message
            for message in provider.requests[2].messages
            if message.role == "tool"
        ]
        self.assertEqual(
            [message.tool_call_id for message in tool_messages],
            ["call:2"],
        )
        await pipeline.close()

    async def test_terminal_record_is_fence_without_result(self):
        """终态记录只写回合围栏，不复述 step 结果；事件与返回值仍保留完整数据。"""
        game = _StreamingGame()
        payload = '{"say": "hello", "actions": []}'
        pipeline = self._build(_StreamingProvider(payload, [payload]), game)
        completed = []
        pipeline.events.on_event(TurnCompleted, completed.append)
        await pipeline.open_role(make_card("npc"))
        result = await pipeline.perceive_role(
            "npc", {"text": "hi"}, source_id="player", message_role="user"
        )
        self.assertTrue(result.blocks)
        self.assertTrue(completed[-1].result.blocks)
        record = next(
            record
            for record in pipeline.records.read()
            if record.kind == "turn_completed"
        )
        persisted = record.data
        self.assertNotIn("result", persisted)
        self.assertNotIn("steps", persisted)
        self.assertEqual(persisted["steps_committed"], 1)
        self.assertGreater(persisted["knowledge_upto"], 0)
        await pipeline.close()

    async def test_executed_action_leaves_self_observation(self):
        """执行的动作写入 relation=self 历史，角色下一回合记得自己做过。"""
        game = _StreamingGame()
        payload = '{"say": "hi", "actions": [{"type": "emote", "name": "wave"}]}'
        pipeline = self._build(_StreamingProvider(payload, [payload]), game)
        await pipeline.open_role(make_card("npc"))
        await pipeline.perceive_role(
            "npc", {"text": "go"}, source_id="player", message_role="user"
        )
        history = pipeline.get_role_history("npc") or ()
        self_obs = [
            entry
            for entry in history
            if entry.kind == "action" and entry.relation == "self"
        ]
        self.assertEqual(len(self_obs), 1)
        self.assertIn("你做了", self_obs[0].text)
        await pipeline.close()

    async def test_delivered_effect_leaves_self_observation(self):
        """发出的效果写入自身历史，记录向谁发送了什么。"""
        game = _StreamingGame()
        payload = (
            '{"say": null, "actions": [], '
            '"effects": [{"kind": "note", "target": "other"}]}'
        )
        pipeline = self._build(_StreamingProvider(payload, [payload]), game)
        api = pipeline.make_api()

        async def note(node, effect):
            """受理但不请求开工。"""
            return EffectResult(False, "ok")

        api.register_effect("note", note, declarable=True)
        await pipeline.open_role(make_card("npc"))
        await pipeline.open_role(make_card("other"))
        await pipeline.perceive_role(
            "npc", {"text": "go"}, source_id="player", message_role="user"
        )
        history = pipeline.get_role_history("npc") or ()
        self_obs = [
            entry
            for entry in history
            if entry.kind == "action" and entry.relation == "self"
        ]
        self.assertEqual(len(self_obs), 1)
        self.assertIn("向 other 发送 note", self_obs[0].text)
        await pipeline.close()

    async def test_interrupted_turn_preserves_tool_results(self):
        """中断回合把已执行工具的结果保留进历史，不随 transcript 丢失。"""
        game = _StreamingGame()
        tools = ToolRegistry()
        tools.register(
            "ping",
            lambda call, role_id: ToolResult(call.call_id, True, {"pong": True}),
            schema={"type": "object", "properties": {}},
        )
        first = (
            '{"say": "intermediate", "actions": [], '
            '"tools": [{"name": "ping", "call_id": "c1"}]}'
        )

        class _BlockSecond:
            """首轮返回工具调用，第二轮永久阻塞。"""

            def __init__(self):
                """初始化调用计数。"""
                self.calls = 0

            async def complete(self, request):
                """首轮工具响应，其后阻塞等待中止。"""
                self.calls += 1
                if self.calls == 1:
                    return LLMResponse(text=first)
                await asyncio.Event().wait()

        pipeline = self._build(_BlockSecond(), game, tools=tools)
        await pipeline.open_role(
            make_card("npc"),
            configs={"tool": {"allowed": ["ping"], "max_rounds": 2}},
        )
        task = asyncio.create_task(
            pipeline.perceive_role(
                "npc", {"text": "hi"}, source_id="player", message_role="user"
            )
        )
        await asyncio.sleep(0.1)
        await pipeline.abort_turn("npc")
        await task
        await pipeline.wait_idle()
        history = pipeline.get_role_history("npc") or ()
        tool_entries = [entry for entry in history if entry.kind == "tool_result"]
        self.assertEqual(len(tool_entries), 1)
        self.assertEqual(tool_entries[0].payload["tool"], "ping")
        await pipeline.close()

    async def test_tool_round_commits_action_before_tool_execution(self):
        """工具轮先提交并交付 say/actions，再执行 tool call。"""
        game = _OrderingGame()
        tools = ToolRegistry()

        def ping(call, role_id):
            """记录工具执行顺序。"""
            game.order.append("tool")
            return ToolResult(call.call_id, True, {"pong": True})

        tools.register(
            "ping", ping, schema={"type": "object", "properties": {}}
        )
        provider = _ToolActionOrderProvider()
        pipeline = self._build(provider, game, tools=tools)
        await pipeline.open_role(
            make_card("npc"),
            configs={"tool": {"allowed": ["ping"], "max_rounds": 2}},
        )
        result = await pipeline.perceive_role(
            "npc", {"text": "hi"}, source_id="player", message_role="user"
        )
        self.assertEqual(game.order, ["Emote", "tool"])
        self.assertEqual(
            [step.response.say for step in result.steps],
            ["checking", "done"],
        )
        action_results = [
            record.data
            for record in pipeline.records.read(kind="action_result")
            if record.data.get("ok")
        ]
        self.assertTrue(
            any(
                ":step:0:action:0" in data.get("action_id", "")
                for data in action_results
            )
        )
        await pipeline.close()

    async def test_aborted_tool_turn_keeps_step_usage(self):
        """工具执行中取消：已提交 step 的 usage 仍按步落账。"""
        tool_started = asyncio.Event()
        game = _StreamingGame()
        tools = ToolRegistry()

        async def ping(call, role_id):
            """阻塞到测试取消。"""
            tool_started.set()
            await asyncio.Event().wait()
            return ToolResult(call.call_id, True, {"pong": True})

        tools.register(
            "ping", ping, schema={"type": "object", "properties": {}}
        )
        pipeline = self._build(
            _UsageToolProvider(), game, tools=tools
        )
        await pipeline.open_role(
            make_card("npc"),
            configs={"tool": {"allowed": ["ping"], "max_rounds": 2}},
        )
        task = asyncio.create_task(
            pipeline.perceive_role(
                "npc", {"text": "hi"}, source_id="player", message_role="user"
            )
        )
        await asyncio.wait_for(tool_started.wait(), timeout=2)
        await pipeline.cancel_role("npc", "user_cancel")
        self.assertIsNone(await task)
        usage = [
            record.data
            for record in pipeline.records.read(kind="turn_usage")
            if record.data.get("role_id") == "npc"
        ]
        self.assertEqual(len(usage), 1)
        self.assertEqual(usage[0]["step"], 0)
        self.assertEqual(usage[0]["steps"], 1)
        self.assertEqual(usage[0]["total_tokens"], 8)
        await pipeline.close()

    async def test_cancel_during_tool_keeps_committed_say(self):
        """工具执行中取消：已提交 step 保留，Turn 以已提交步数中止。"""
        tool_started = asyncio.Event()
        game = _StreamingGame()
        tools = ToolRegistry()

        async def ping(call, role_id):
            """阻塞到测试取消。"""
            tool_started.set()
            await asyncio.Event().wait()
            return ToolResult(call.call_id, True, {"pong": True})

        tools.register(
            "ping", ping, schema={"type": "object", "properties": {}}
        )
        pipeline = self._build(
            _BlockingToolProvider(), game, tools=tools
        )
        await pipeline.open_role(
            make_card("npc"),
            configs={"tool": {"allowed": ["ping"], "max_rounds": 2}},
        )
        task = asyncio.create_task(
            pipeline.perceive_role(
                "npc", {"text": "hi"}, source_id="player", message_role="user"
            )
        )
        await asyncio.wait_for(tool_started.wait(), timeout=2)
        await pipeline.cancel_role("npc", "user_cancel")
        self.assertIsNone(await task)
        history = pipeline.get_role_history("npc") or ()
        self.assertEqual(history[-1].payload, {"text": "checking"})
        aborted = [
            record.data
            for record in pipeline.records.read()
            if record.kind == "turn_aborted"
        ]
        self.assertEqual(aborted[-1]["steps_committed"], 1)
        await pipeline.close()

    async def test_stale_streamed_step_keeps_say_drops_action(self):
        """世界版本过期：已流出 say 保留，actions/effects 不执行，Turn 中止。"""
        game = _RevisionGame()
        provider = _StaleStreamProvider()
        pipeline = self._build(provider, game)
        await pipeline.open_role(
            make_card("npc"),
            configs={"context": {"max_refresh_rounds": 0}},
        )
        aborted = []
        pipeline.events.on_event(TurnAborted, aborted.append)
        task = asyncio.create_task(
            pipeline.perceive_role(
                "npc", {"text": "hi"}, source_id="player", message_role="user"
            )
        )
        await asyncio.wait_for(game.first_fragment.wait(), timeout=2)
        game.revision = 1
        provider.gate.set()
        result = await asyncio.wait_for(task, timeout=2)
        self.assertIsNone(result)
        history = pipeline.get_role_history("npc") or ()
        self.assertEqual(history[-1].payload, {"text": "stale"})
        self.assertEqual(game.executed, [])
        self.assertEqual(aborted[-1].reason, "stale_game_view")
        self.assertEqual(aborted[-1].steps_committed, 1)
        await pipeline.close()

    async def test_precommit_rejection_keeps_spoken_say_only(self):
        """precommit 拒绝：已流出的 say 写入历史，动作不执行。"""
        game = _StreamingGame()
        payload = '{"say": "spoken", "actions": [{"type": "emote", "name": "wave"}]}'
        provider = _StreamingProvider(payload, [payload])
        pipeline = self._build(provider, game)
        pipeline.make_api().register_precommit_policy(lambda turn: None)
        await pipeline.open_role(make_card("npc"))
        aborted = []
        pipeline.events.on_event(TurnAborted, aborted.append)
        result = await pipeline.perceive_role(
            "npc", {"text": "hi"}, source_id="player", message_role="user"
        )
        self.assertIsNone(result)
        history = pipeline.get_role_history("npc") or ()
        self.assertEqual(history[-1].payload, {"text": "spoken"})
        self.assertEqual(game.executed, [])
        self.assertEqual(aborted[-1].reason, "precommit_rejected")
        self.assertEqual(aborted[-1].steps_committed, 1)
        await pipeline.close()

    async def test_streamed_steps_append_after_refresh(self):
        """刷新后的生成成为新 step，已流出内容保留并逐条提交。"""
        game = _StreamingGame()
        provider = _TwoSegmentStreamProvider()
        pipeline = self._build(provider, game)
        await pipeline.open_role(make_card("npc"))
        task = asyncio.create_task(
            pipeline.perceive_role(
                "npc", {"text": "hi"}, source_id="player", message_role="user"
            )
        )
        await asyncio.wait_for(game.first_fragment.wait(), timeout=2)
        await pipeline.perceive_role(
            "npc",
            {"text": "update"},
            source_id="world",
            activation=Activation.NEVER,
        )
        provider.gate.set()
        result = await asyncio.wait_for(task, timeout=2)
        self.assertEqual(provider.calls, 2)
        self.assertEqual("".join(game.fragments), "half and more")
        self.assertEqual(result.response.say, " and more")
        self.assertEqual(len(result.steps), 2)
        self.assertEqual(
            [step.response.say for step in result.steps],
            ["half", " and more"],
        )
        history = pipeline.get_role_history("npc") or ()
        self.assertEqual(
            [entry.payload for entry in history[-2:]],
            [{"text": "half"}, {"text": " and more"}],
        )
        await pipeline.close()

    async def test_cancel_commits_already_streamed_say(self):
        """提交前取消时，已流出的台词写入最小历史并发布部分提交事实。"""
        game = _StreamingGame()
        pipeline = self._build(_HangingStreamProvider(), game)
        await pipeline.open_role(make_card("npc"))
        events = []
        pipeline.events.on_event(PartialStepCommitted, events.append)
        task = asyncio.create_task(
            pipeline.perceive_role(
                "npc", {"text": "hi"}, source_id="player", message_role="user"
            )
        )
        await asyncio.wait_for(game.first_fragment.wait(), timeout=2)
        await pipeline.cancel_role("npc", "user_cancel")
        self.assertIsNone(await task)
        history = pipeline.get_role_history("npc") or ()
        self.assertEqual(history[-1].payload, {"text": "half"})
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].say, "half")
        await pipeline.close()


class TurnLifecycleTest(unittest.IsolatedAsyncioTestCase):
    """主动关闭、启动对账、幂等与合并的端到端行为。"""

    async def test_abort_turn_precommit_returns_aborted(self):
        """主动关闭提交前 Turn：返回 aborted，调用方得到 None。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = RuntimeIntegrityGatedSpeak()
            h = await build_scenario(provider, save_dir=directory)
            running = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    message_role="user",
                )
            )
            await asyncio.sleep(0.05)
            outcome = await h.pipeline.abort_turn("blacksmith")
            self.assertIs(outcome, TurnAbortOutcome.ABORTED)
            self.assertIsNone(await running)
            await h.pipeline.wait_idle()
            kinds = [
                entry.kind
                for entry in h.pipeline.get_role_history("blacksmith")
            ]
            self.assertEqual(kinds, ["message"])
            api_outcome = await h.pipeline.abort_turn("blacksmith")
            self.assertIs(api_outcome, TurnAbortOutcome.NO_TURN)

    async def test_abort_turn_postcommit_returns_compensated(self):
        """提交后主动关闭只能等交付完成，并返回 compensated。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = FirstEffectThenSecond()
            h = await build_scenario(provider, save_dir=directory)
            entered = asyncio.Event()
            gate = asyncio.Event()
            api = h.pipeline.make_api()

            async def block(node, effect):
                """在目标角色里阻塞效果投递。"""
                entered.set()
                await gate.wait()
                return EffectResult(False, "released")

            api.register_effect("block", block, declarable=True)
            running = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "go"},
                    source_id="player",
                    message_role="user",
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            aborting = asyncio.create_task(
                h.pipeline.abort_turn("blacksmith")
            )
            await asyncio.sleep(0.05)
            gate.set()

            outcome = await asyncio.wait_for(aborting, timeout=1.0)
            self.assertIs(outcome, TurnAbortOutcome.COMPENSATED)
            self.assertIsNone(await asyncio.wait_for(running, timeout=1.0))
            self.assertEqual(
                [
                    entry.payload.get("text")
                    for entry in h.pipeline.get_role_history("blacksmith")
                    if entry.kind == "speech"
                ],
                ["first"],
            )
            self.assertEqual(provider.calls, 1)
            api.close()

    async def test_abort_turn_timeout_returns_timeout(self):
        """回合抑制取消时 abort_turn 只报告 timeout，不假装已停止。"""
        class UnstoppableProvider:
            """取消后继续等待的 provider，用于制造 timeout 窗口。"""

            def __init__(self) -> None:
                """创建释放事件与调用计数。"""
                self.calls = 0
                self.release = asyncio.Event()

            async def complete(self, request):
                """吞掉取消并等待显式释放。"""
                self.calls += 1
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    await self.release.wait()
                return LLMResponse(
                    text=json.dumps({"say": "late", "actions": []})
                )

        with tempfile.TemporaryDirectory() as directory:
            provider = UnstoppableProvider()
            h = await build_scenario(provider, save_dir=directory)
            running = asyncio.create_task(
                h.pipeline.perceive_role(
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
            outcome = await h.pipeline.abort_turn(
                "blacksmith", timeout=0.05
            )
            self.assertIs(outcome, TurnAbortOutcome.TIMEOUT)
            provider.release.set()
            self.assertIsNone(await asyncio.wait_for(running, timeout=2.0))
            await asyncio.wait_for(h.pipeline.wait_idle(), timeout=2.0)

    async def test_duplicate_idempotency_key_skips_observation(self):
        """带幂等键的重复投递只写一条观察，不产生第二个回合。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingSpeak()
            h = await build_scenario(provider, save_dir=directory)
            first = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "dup"},
                source_id="player",
                idempotency_key="k-1",
            )
            second = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "dup"},
                source_id="player",
                idempotency_key="k-1",
            )
            self.assertIsNotNone(first)
            self.assertIsNone(second)
            self.assertEqual(provider.calls, 1)
            texts = [
                entry.payload.get("text")
                for entry in h.pipeline.get_role_history("blacksmith")
                if entry.kind == "message"
            ]
            self.assertEqual(texts.count("dup"), 1)
            inputs = [
                record
                for record in h.pipeline.records.read(kind="input_received")
                if record.data.get("idempotency_key") == "k-1"
            ]
            self.assertEqual(len(inputs), 1)

    async def test_concurrent_duplicate_effect_is_delivered_once(self):
        """同一幂等键在路由等待期间也只有一个请求能进入投递。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            api = h.pipeline.make_api()
            entered = asyncio.Event()
            release = asyncio.Event()
            received = []

            async def handler(node, effect):
                """记录一次效果受理。"""
                received.append(effect)
                return EffectResult(False, "ok")

            async def block(effect):
                """首个请求在路由中间件中阻塞。"""
                entered.set()
                await release.wait()
                return effect

            api.register_effect("ping", handler, declarable=True)
            api.register_route_middleware(block)
            effect = Effect(
                "elder",
                "blacksmith",
                "ping",
                data={"text": "one"},
                idempotency_key="dup-route",
            )
            first = asyncio.create_task(h.pipeline.deliver_effect(effect))
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            second = await h.pipeline.deliver_effect(
                replace(effect, data={"text": "two"})
            )
            self.assertFalse(second.accepted)
            self.assertEqual(second.reason, "duplicate_inflight")
            release.set()
            first_receipt = await asyncio.wait_for(first, timeout=1.0)
            self.assertTrue(first_receipt.accepted)
            self.assertEqual([item.data["text"] for item in received], ["one"])
            intents = [
                record
                for record in h.store.read(kind="effect_intent")
                if record.data.get("idempotency_key") == "dup-route"
            ]
            self.assertEqual(len(intents), 1)
            await h.pipeline.close()

    async def test_effect_outbox_is_reported_and_resolved(self):
        """启动时报告未落地 effect，宿主 resolve 后不再出现。"""
        game = _StreamingGame()
        pipeline = Pipeline(
            llm_provider=CountingSpeak(),
            context_builder=ContextBuilder(),
            record_store=MemoryRecordStore(),
            game_input=game,
            game_output=game,
        )
        install_preset(pipeline, preset="minimal", actions=True)
        pipeline.records.append(
            "effect_intent",
            {
                "role_id": "npc",
                "source_id": "player",
                "kind": "perceive",
                "turn_id": "t-1",
                "idempotency_key": "effect-1",
            },
        )
        reported = []
        pipeline.events.on_event(EffectRecoveryNeeded, reported.append)
        await pipeline.open_role(make_card("npc"))
        self.assertEqual(
            [item.idempotency_key for item in pipeline.recovery_report.effects],
            ["effect-1"],
        )
        self.assertEqual(
            [event.idempotency_key for event in reported], ["effect-1"]
        )
        duplicate = await pipeline.perceive_role(
            "npc",
            {"text": "duplicate"},
            source_id="player",
            idempotency_key="effect-1",
        )
        self.assertIsNone(duplicate)
        self.assertEqual(
            pipeline.records.read(kind="input_received"), []
        )
        self.assertTrue(
            pipeline.resolve_effect(
                "effect-1", delivered=False, reason="host_lost"
            )
        )
        self.assertEqual(pipeline.recovery_report.effects, ())
        self.assertFalse(
            pipeline.resolve_effect(
                "effect-1", delivered=False, reason="host_lost"
            )
        )
        receipt = await pipeline.deliver_effect(
            Effect(
                "player",
                "npc",
                "perceive",
                data={"text": "late"},
                activation=Activation.AUTO,
                idempotency_key="effect-1",
            )
        )
        self.assertFalse(receipt.accepted)
        self.assertIsNone(receipt.turn_result)
        await pipeline.close()

    async def test_two_deferred_intents_merge_into_running_turn(self):
        """两个忙时意图合并；当前回合看到后共享同一结果。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = RuntimeIntegrityGatedSpeak()
            h = await build_scenario(provider, save_dir=directory)
            await h.pipeline.update_edge(
                "elder", "blacksmith", {"can_activate": True}
            )
            running = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    message_role="user",
                )
            )
            await asyncio.sleep(0.05)
            left = asyncio.create_task(
                h.pipeline.deliver_effect(
                    Effect(
                        "elder",
                        "blacksmith",
                        "speech",
                        data={"text": "A"},
                        activation=Activation.AUTO,
                    )
                )
            )
            right = asyncio.create_task(
                h.pipeline.deliver_effect(
                    Effect(
                        "elder",
                        "blacksmith",
                        "speech",
                        data={"text": "B"},
                        activation=Activation.AUTO,
                    )
                )
            )
            await asyncio.sleep(0.05)
            provider.gate.set()
            result = await asyncio.wait_for(running, timeout=2.0)
            left_receipt = await asyncio.wait_for(left, timeout=2.0)
            right_receipt = await asyncio.wait_for(right, timeout=2.0)
            await h.pipeline.wait_idle()
            self.assertEqual(result.response.say, "say2")
            self.assertEqual(provider.calls, 2)
            self.assertIs(left_receipt.turn_result, result)
            self.assertIs(right_receipt.turn_result, result)

    async def test_startup_recovery_repairs_and_restarts(self):
        """启动对账修复悬空 Turn，并用 origin_turn_id 重开新回合。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            await h.pipeline.close()
            h.store.append(
                "turn_started",
                suspended_turn("blacksmith", "blacksmith:fake", "recover"),
            )
            provider = CountingSpeak()
            h2 = await build_scenario(provider, save_dir=directory)
            await asyncio.wait_for(h2.pipeline.wait_idle(), timeout=2.0)
            self.assertEqual(provider.calls, 1)
            self.assertEqual(
                [turn.turn_id for turn in h2.pipeline.recovery_report.turns],
                ["blacksmith:fake"],
            )
            records = h2.store.read()
            self.assertTrue(
                any(record.kind == "turn_recovered" for record in records)
            )
            self.assertTrue(
                any(
                    record.kind == "turn_started"
                    and record.data.get("origin_turn_id") == "blacksmith:fake"
                    for record in records
                )
            )
            self.assertIn(
                "recover",
                [
                    record.data.get("trigger", {}).get("data", {}).get("text")
                    for record in records
                    if record.kind == "turn_started"
                ],
            )

    async def test_recovery_cache_and_role_checkpoint_fast_forward(self):
        """干净关闭后缓存与角色检查点生效，重开不再全量解析旧记录。"""
        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "recovery-cache.json"
            record_path = Path(directory) / "records.jsonl"
            game = _StreamingGame()
            first_store = JsonRecordStore(record_path)
            first = Pipeline(
                llm_provider=CountingSpeak(),
                context_builder=ContextBuilder(),
                record_store=first_store,
                game_input=game,
                game_output=game,
                recovery_cache_path=cache_path,
            )
            await first.open_role(make_card("cached"))
            await first.perceive_role(
                "cached",
                {"text": "hello"},
                source_id="game",
                activation=Activation.FORCE,
            )
            await asyncio.wait_for(first.wait_idle(), timeout=2.0)
            await first.close()
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertGreater(cache["record_seq"], 0)
            sidecars = list(
                (Path(directory) / "role-checkpoints").glob(
                    "*.ckpt.jsonl"
                )
            )
            self.assertEqual(len(sidecars), 1)

            spy = _ReadSpyStore(JsonRecordStore(record_path))
            provider = CountingSpeak()
            second = Pipeline(
                llm_provider=provider,
                context_builder=ContextBuilder(),
                record_store=spy,
                game_input=game,
                game_output=game,
                recovery_cache_path=cache_path,
            )
            recovered = []
            second.events.on_event(TurnRecovered, recovered.append)
            await second.open_role(make_card("cached"))
            await asyncio.wait_for(second.wait_idle(), timeout=2.0)
            self.assertEqual(second.recovery_report.turns, ())
            self.assertEqual(recovered, [])
            self.assertEqual(provider.calls, 0)
            self.assertTrue(
                any(
                    after_seq > 0 and kind is None
                    for after_seq, kind in spy.reads
                )
            )
            self.assertNotIn((0, None), spy.reads)
            self.assertEqual(
                second.get_role_history("cached")[0].payload["text"],
                "hello",
            )
            await second.close()

    async def test_recovery_cache_anchor_rejects_rewritten_stream(self):
        """记录流清空重写后缓存锚点不匹配，回退全量重放。"""
        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "recovery-cache.json"
            record_path = Path(directory) / "records.jsonl"
            game = _StreamingGame()
            first = Pipeline(
                llm_provider=CountingSpeak(),
                context_builder=ContextBuilder(),
                record_store=JsonRecordStore(record_path),
                game_input=game,
                game_output=game,
                recovery_cache_path=cache_path,
            )
            await first.open_role(make_card("cached"))
            await first.perceive_role(
                "cached",
                {"text": "old"},
                source_id="game",
                activation=Activation.FORCE,
            )
            await asyncio.wait_for(first.wait_idle(), timeout=2.0)
            await first.close()
            cache = json.loads(cache_path.read_text(encoding="utf-8"))

            store = JsonRecordStore(record_path)
            store.clear()
            for index in range(1, cache["record_seq"] + 1):
                store.append("filler", {"index": index})

            second = Pipeline(
                llm_provider=CountingSpeak(),
                context_builder=ContextBuilder(),
                record_store=store,
                game_input=game,
                game_output=game,
                recovery_cache_path=cache_path,
            )
            with self.assertLogs(
                "conversation.runtime.runtime", level="WARNING"
            ) as logs:
                await second.open_role(make_card("cached"))
            self.assertTrue(
                any("锚点" in line for line in logs.output)
            )
            self.assertEqual(second.recovery_report.turns, ())
            await second.close()

    def test_recovery_cache_version_mismatch_is_ignored(self):
        """旧版本启动缓存直接失效，由调用方回退全量重放。"""
        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "recovery-cache.json"
            cache_path.write_text(
                json.dumps({"version": 5}), encoding="utf-8"
            )
            self.assertIsNone(load_recovery_cache(cache_path))

    async def test_recovery_failure_can_retry_on_same_runtime(self):
        """首次对账失败后，同一 runtime 的下一次 open 会重新对账。"""
        game = _StreamingGame()
        store = _FlakyReadStore(MemoryRecordStore())
        pipeline = Pipeline(
            llm_provider=CountingSpeak(),
            context_builder=ContextBuilder(),
            record_store=store,
            game_input=game,
            game_output=game,
        )
        with self.assertRaises(OSError):
            await pipeline.open_role(make_card("retry"))
        await pipeline.open_role(make_card("retry"))
        self.assertEqual(pipeline.list_role_ids(), ("retry",))
        self.assertEqual(pipeline.recovery_report.turns, ())
        await pipeline.close()

    async def test_model_timeout_uses_provider_budget_not_processing(self):
        """模型等待超时走 provider 降级，不产生 processing_timeout。"""
        with tempfile.TemporaryDirectory() as directory:
            game = _StreamingGame()
            pipeline = Pipeline(
                llm_provider=_HangingProvider(),
                context_builder=ContextBuilder(),
                record_store=JsonRecordStore(
                    Path(directory) / "records.jsonl"
                ),
                game_input=game,
                game_output=game,
                llm_timeout_seconds=0.05,
            )
            await pipeline.open_role(make_card("timeout"))
            aborted = []
            pipeline.events.on_event(TurnAborted, aborted.append)
            result = await asyncio.wait_for(
                pipeline.perceive_role(
                    "timeout",
                    {"text": "slow"},
                    source_id="game",
                    activation=Activation.FORCE,
                ),
                timeout=2.0,
            )
            self.assertIsNotNone(result)
            self.assertEqual(result.response.say, "……")
            self.assertEqual(aborted, [])
            records = pipeline.records.read()
            self.assertFalse(
                [record for record in records if record.kind == "turn_aborted"]
            )
            self.assertTrue(
                any(
                    record.kind == "model_error"
                    and record.data.get("reason") == "provider_timeout"
                    for record in records
                )
            )
            await asyncio.wait_for(pipeline.wait_idle(), timeout=2.0)
            await pipeline.close()

    async def test_processing_timeout_aborts_with_distinct_reason(self):
        """系统处理阻塞时按 processing_timeout 中止，而不是模型超时。"""
        game = _StreamingGame()
        pipeline = Pipeline(
            llm_provider=CountingSpeak(),
            context_builder=ContextBuilder(),
            record_store=MemoryRecordStore(),
            game_input=game,
            game_output=game,
            processing_timeout_seconds=0.05,
        )
        install_preset(pipeline, preset="minimal", actions=True)
        entered = asyncio.Event()

        async def block(event):
            """阻塞在解析事实观察处，等待处理预算超时。"""
            entered.set()
            await asyncio.Event().wait()

        pipeline.events.on_event(ResponseParsed, block)
        await pipeline.open_role(make_card("timeout"))
        aborted = []
        pipeline.events.on_event(TurnAborted, aborted.append)
        task = asyncio.create_task(
            pipeline.perceive_role(
                "timeout",
                {"text": "slow"},
                source_id="game",
                activation=Activation.FORCE,
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        result = await asyncio.wait_for(task, timeout=2.0)
        self.assertIsNone(result)
        self.assertEqual(aborted[-1].reason, "processing_timeout")
        self.assertTrue(
            any(
                record.kind == "turn_aborted"
                and record.data.get("reason") == "processing_timeout"
                for record in pipeline.records.read()
            )
        )
        await asyncio.wait_for(pipeline.wait_idle(), timeout=2.0)
        await pipeline.close()

    async def test_processing_timeout_excludes_model_wait(self):
        """模型等待不占系统处理预算，慢 provider 仍可正常完成。"""
        class SlowProvider:
            """等待超过处理预算后返回台词。"""

            async def complete(self, request: LLMRequest) -> LLMResponse:
                """模拟网络慢但未超过模型超时。"""
                await asyncio.sleep(0.12)
                return LLMResponse(text='{"say": "slow", "actions": []}')

        game = _StreamingGame()
        pipeline = Pipeline(
            llm_provider=SlowProvider(),
            context_builder=ContextBuilder(),
            record_store=MemoryRecordStore(),
            game_input=game,
            game_output=game,
            llm_timeout_seconds=1.0,
            processing_timeout_seconds=0.05,
        )
        install_preset(pipeline, preset="minimal", actions=True)
        await pipeline.open_role(make_card("timeout"))
        aborted = []
        pipeline.events.on_event(TurnAborted, aborted.append)
        result = await asyncio.wait_for(
            pipeline.perceive_role(
                "timeout",
                {"text": "slow"},
                source_id="game",
                activation=Activation.FORCE,
            ),
            timeout=2.0,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result.response.say, "slow")
        self.assertEqual(aborted, [])
        await asyncio.wait_for(pipeline.wait_idle(), timeout=2.0)
        await pipeline.close()

    async def test_recovery_reports_committed_steps(self):
        """有已提交 step 的未完成 Turn 只修复，并报告提交步数。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            await h.pipeline.close()
            h.store.append(
                "turn_started",
                suspended_turn("blacksmith", "blacksmith:multi", "multi"),
            )
            for step in range(2):
                h.store.append(
                    "role_patch_committed",
                    {
                        "role_id": "blacksmith",
                        "turn_id": "blacksmith:multi",
                        "step": step,
                        "patch": {},
                    },
                )
            provider = CountingSpeak()
            h2 = await build_scenario(provider, save_dir=directory)
            await asyncio.wait_for(h2.pipeline.wait_idle(), timeout=2.0)
            turns = h2.pipeline.recovery_report.turns
            self.assertEqual(len(turns), 1)
            self.assertEqual(turns[0].steps_committed, 2)
            self.assertTrue(turns[0].committed)
            self.assertEqual(provider.calls, 0)

    async def test_persisted_restart_intent_resumes_without_open_turn(self):
        """已落地的重开意图在下次启动继续发票，即使没有悬空 Turn。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            await h.pipeline.close()
            h.store.append(
                "turn_recovered",
                {
                    "role_id": "blacksmith",
                    "turn_id": "blacksmith:old",
                    "action": "repair_and_restart",
                    "status": "started_precommit",
                    "committed": False,
                    "trigger": perceive_trigger("blacksmith", "resume"),
                    "observation_seq": 0,
                    "required": False,
                    "reason": "startup_reconcile",
                },
            )
            provider = CountingSpeak()
            h2 = await build_scenario(provider, save_dir=directory)
            await asyncio.wait_for(h2.pipeline.wait_idle(), timeout=2.0)
            self.assertEqual(h2.pipeline.recovery_report.turns, ())
            self.assertEqual(provider.calls, 1)
            self.assertTrue(
                any(
                    record.kind == "turn_started"
                    and record.data.get("origin_turn_id")
                    == "blacksmith:old"
                    for record in h2.store.read()
                )
            )

    async def test_cached_restart_intent_survives_clean_shutdown(self):
        """重开意图写入启动缓存；未打开角色时关闭，下次启动仍能续跑。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            await h.pipeline.close()
            h.store.append(
                "turn_started",
                suspended_turn("blacksmith", "blacksmith:cached", "cached"),
            )
            cache_path = Path(directory) / "recovery-cache.json"
            first = Pipeline(
                llm_provider=CountingSpeak(),
                context_builder=ContextBuilder(),
                record_store=h.store,
                game_input=h.game,
                game_output=h.game,
                recovery_cache_path=cache_path,
            )
            await first.open_role(make_card("elder"))
            await first.close()
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertIn("blacksmith", cache["restart_intents"])

            provider = CountingSpeak()
            second = Pipeline(
                llm_provider=provider,
                context_builder=ContextBuilder(),
                record_store=h.store,
                game_input=h.game,
                game_output=h.game,
                recovery_cache_path=cache_path,
            )
            await second.open_role(make_card("blacksmith"))
            await asyncio.wait_for(second.wait_idle(), timeout=2.0)
            self.assertEqual(provider.calls, 1)
            self.assertTrue(
                any(
                    record.kind == "turn_started"
                    and record.data.get("origin_turn_id")
                    == "blacksmith:cached"
                    for record in h.store.read()
                )
            )
            await second.close()

    async def test_restart_budget_parks_exhausted_intent(self):
        """持久化重开意图达到上限后只报告停车，不再自动重开。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            await h.pipeline.close()
            h.store.append(
                "turn_recovered",
                {
                    "role_id": "blacksmith",
                    "turn_id": "blacksmith:old",
                    "action": "repair_and_restart",
                    "status": "started_precommit",
                    "committed": False,
                    "trigger": perceive_trigger("blacksmith", "resume"),
                    "observation_seq": 0,
                    "required": False,
                    "restart_attempts": 3,
                    "reason": "startup_reconcile",
                },
            )
            provider = CountingSpeak()
            pipeline = Pipeline(
                llm_provider=provider,
                context_builder=ContextBuilder(),
                record_store=h.store,
                game_input=h.game,
                game_output=h.game,
                recovery_cache_path=Path(directory) / "recovery-cache.json",
                runtime_kwargs={"recovery_restart_limit": 3},
            )
            recovered = []
            pipeline.events.on_event(TurnRecovered, recovered.append)
            await pipeline.open_role(make_card("blacksmith"))
            await asyncio.wait_for(pipeline.wait_idle(), timeout=2.0)
            self.assertEqual(provider.calls, 0)
            self.assertEqual(len(recovered), 1)
            self.assertTrue(recovered[0].restart_exhausted)
            self.assertEqual(recovered[0].action, "repair")
            self.assertFalse(
                any(
                    record.kind == "turn_started"
                    and record.data.get("origin_turn_id")
                    == "blacksmith:old"
                    for record in h.store.read()
                )
            )
            parked = pipeline.recovery_report.turns
            self.assertEqual(len(parked), 1)
            self.assertTrue(parked[0].restart_exhausted)
            await pipeline.close()

    async def test_restart_budget_parks_exhausted_turn(self):
        """未完成 Turn 的重开次数达上限后只修复，不再发票。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            await h.pipeline.close()
            h.store.append(
                "turn_started",
                suspended_turn(
                    "blacksmith",
                    "blacksmith:crash",
                    "crash",
                    meta={"restart_attempts": 3},
                ),
            )
            provider = CountingSpeak()
            pipeline = Pipeline(
                llm_provider=provider,
                context_builder=ContextBuilder(),
                record_store=h.store,
                game_input=h.game,
                game_output=h.game,
                recovery_cache_path=Path(directory) / "recovery-cache.json",
                runtime_kwargs={"recovery_restart_limit": 3},
            )
            recovered = []
            pipeline.events.on_event(TurnRecovered, recovered.append)
            await pipeline.open_role(make_card("blacksmith"))
            await asyncio.wait_for(pipeline.wait_idle(), timeout=2.0)
            self.assertEqual(provider.calls, 0)
            self.assertTrue(recovered[-1].restart_exhausted)
            self.assertEqual(recovered[-1].action, "repair")
            self.assertTrue(
                pipeline.recovery_report.turns[-1].restart_exhausted
            )
            self.assertFalse(
                any(
                    record.kind == "turn_started"
                    and record.data.get("origin_turn_id")
                    == "blacksmith:crash"
                    for record in h.store.read()
                )
            )
            await pipeline.close()

    async def test_restart_budget_propagates_attempts(self):
        """未达上限的重开把已消费次数带进新票，供下次崩溃继续计数。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            await h.pipeline.close()
            h.store.append(
                "turn_started",
                suspended_turn(
                    "blacksmith",
                    "blacksmith:crash",
                    "crash",
                    meta={"restart_attempts": 2},
                ),
            )
            provider = CountingSpeak()
            pipeline = Pipeline(
                llm_provider=provider,
                context_builder=ContextBuilder(),
                record_store=h.store,
                game_input=h.game,
                game_output=h.game,
                recovery_cache_path=Path(directory) / "recovery-cache.json",
                runtime_kwargs={"recovery_restart_limit": 3},
            )
            await pipeline.open_role(make_card("blacksmith"))
            await asyncio.wait_for(pipeline.wait_idle(), timeout=2.0)
            self.assertEqual(provider.calls, 1)
            starts = [
                record
                for record in h.store.read()
                if record.kind == "turn_started"
                and record.data.get("origin_turn_id") == "blacksmith:crash"
            ]
            self.assertTrue(starts)
            self.assertEqual(
                starts[-1].data["meta"]["restart_attempts"], 3
            )
            await pipeline.close()

    def test_restart_intent_is_consumed_by_origin_ticket(self):
        """重开票以 origin_turn_id 消费意图，后续折叠不再保留。"""
        store = MemoryRecordStore()
        store.append(
            "turn_recovered",
            {
                "role_id": "npc",
                "turn_id": "npc:old",
                "action": "repair_and_restart",
                "trigger": perceive_trigger("npc", "resume"),
                "observation_seq": 0,
                "required": False,
            },
        )
        self.assertIn("npc", fold_restart_intents(store.read()))
        store.append(
            "turn_ticket",
            {
                "role_id": "npc",
                "turn_id": "npc:new",
                "ticket_id": "npc:new",
                "meta": {"origin_turn_id": "npc:old"},
            },
        )
        self.assertEqual(fold_restart_intents(store.read()), {})

    async def test_canceled_ticket_is_not_restarted(self):
        """已撤票的 admitted-only 意图不会被启动对账重开。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            await h.pipeline.close()
            trigger = perceive_trigger("blacksmith", "canceled")
            h.store.append(
                "turn_ticket",
                {
                    "role_id": "blacksmith",
                    "turn_id": "blacksmith:old",
                    "ticket_id": "blacksmith:old",
                    "trigger": trigger,
                    "observation_seq": 0,
                    "required": False,
                },
            )
            h.store.append(
                "ticket_canceled",
                {
                    "role_id": "blacksmith",
                    "ticket_id": "blacksmith:old",
                    "reason": "canceled",
                },
            )
            provider = CountingSpeak()
            h2 = await build_scenario(provider, save_dir=directory)
            await asyncio.wait_for(h2.pipeline.wait_idle(), timeout=2.0)
            self.assertEqual(provider.calls, 0)
            self.assertEqual(h2.pipeline.recovery_report.turns, ())


    async def test_stale_game_view_aborts_commit(self):
        """提交前游戏视图 revision 变化且不刷新时，Turn 以 stale 中止。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = RuntimeIntegrityGatedSpeak()
            h = await build_scenario(provider, save_dir=directory)
            h.pipeline.update_role_card(
                "blacksmith", {"configs": {"context": {"max_refresh_rounds": 0}}}
            )
            original = h.game.get_role_view
            revision = {"value": 0}

            def view(role_id):
                current = original(role_id)
                return (
                    replace(current, revision=revision["value"])
                    if current is not None
                    else None
                )

            h.game.get_role_view = view
            running = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    message_role="user",
                )
            )
            # 等上下文版本在模型请求前被抓取，避免用固定 sleep 竞速。
            deadline = asyncio.get_running_loop().time() + 1.0
            while provider.calls == 0:
                if asyncio.get_running_loop().time() >= deadline:
                    self.fail("provider 未被调用")
                await asyncio.sleep(0.01)
            revision["value"] = 1
            provider.gate.set()
            self.assertIsNone(await asyncio.wait_for(running, timeout=2.0))
            await h.pipeline.wait_idle()
            self.assertTrue(
                any(
                    record.kind == "turn_aborted"
                    and record.data.get("reason") == "stale_game_view"
                    for record in h.store.read()
                )
            )

    async def test_pending_intent_survives_restart(self):
        """忙时 pending 批次写入记录，重启后恢复但不自动出票（软/硬都如此）。"""
        for required in (False, True):
            with self.subTest(required=required):
                with tempfile.TemporaryDirectory() as directory:
                    h = await build_scenario(CountingSpeak(), save_dir=directory)
                    await h.pipeline.close()
                    trigger = {
                        "source_id": "game",
                        "target_id": "blacksmith",
                        "kind": "perceive",
                        "data": {"text": "pending"},
                        "message_role": "system",
                        "activation": "auto",
                        "preempt": False,
                        "reason": "",
                        "meta": {},
                        "idempotency_key": "pending-1",
                    }
                    h.store.append(
                        "activation_pending",
                        {
                            "role_id": "blacksmith",
                            "trigger": trigger,
                            "observation_seq": 0,
                            "required": required,
                            "enqueued_at": 0.0,
                            "reason": "deferred",
                            "idempotency_key": "pending-1",
                        },
                    )
                    provider = CountingSpeak()
                    h2 = await build_scenario(provider, save_dir=directory)
                    await asyncio.wait_for(
                        h2.pipeline.wait_idle(), timeout=2.0
                    )
                    self.assertEqual(provider.calls, 0)
                    turns = h2.pipeline.recovery_report.turns
                    self.assertEqual(
                        [turn.status for turn in turns], ["pending"]
                    )
                    self.assertEqual(
                        [turn.required for turn in turns], [required]
                    )
                    runtime = h2.pipeline.runtime.get_role_runtime(
                        "blacksmith"
                    )
                    self.assertIsNotNone(runtime.pending)
                    self.assertEqual(runtime.pending.required, required)
                    result = await h2.pipeline.perceive_role(
                        "blacksmith", {"text": "next"}, source_id="player"
                    )
                    await asyncio.wait_for(
                        h2.pipeline.wait_idle(), timeout=2.0
                    )
                    self.assertEqual(provider.calls, 1)
                    self.assertIsNotNone(result)

    async def test_required_pending_restored_after_restart_settles(self):
        """悬空回合重开后，被抑制的必跑 pending 在 settle 后放行。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            await h.pipeline.close()
            recover_trigger = {
                "source_id": "game",
                "target_id": "blacksmith",
                "kind": "perceive",
                "data": {"text": "recover"},
                "message_role": "system",
                "activation": "auto",
                "preempt": False,
                "reason": "",
                "meta": {},
                "idempotency_key": "",
            }
            pending_trigger = {
                **recover_trigger,
                "data": {"text": "must"},
                "idempotency_key": "pending-hard",
            }
            h.store.append_many(
                [
                    (
                        "turn_started",
                        {
                            "role_id": "blacksmith",
                            "turn_id": "blacksmith:fake",
                            "turn_seq": 999,
                            "trigger": recover_trigger,
                            "observation_seq": 0,
                            "required": False,
                            "meta": {},
                        },
                    ),
                    (
                        "activation_pending",
                        {
                            "role_id": "blacksmith",
                            "trigger": pending_trigger,
                            "observation_seq": 0,
                            "required": True,
                            "enqueued_at": 0.0,
                            "reason": "deferred",
                            "idempotency_key": "pending-hard",
                        },
                    ),
                ]
            )
            provider = CountingSpeak()
            h2 = await build_scenario(provider, save_dir=directory)
            await asyncio.wait_for(h2.pipeline.wait_idle(), timeout=2.0)
            self.assertEqual(provider.calls, 2)
            node = h2.pipeline.runtime.get_role_runtime("blacksmith")
            self.assertIsNone(node.pending)
            tickets = h2.store.read(kind="turn_ticket")
            self.assertEqual(
                [ticket.data["required"] for ticket in tickets],
                [False, True],
            )

    async def test_pending_is_reported_alongside_postcommit_turn(self):
        """提交后残留 Turn 与 pending 同时存在时，pending 只报告不自动出票。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            await h.pipeline.close()
            finished_trigger = {
                "source_id": "game",
                "target_id": "blacksmith",
                "kind": "perceive",
                "data": {"text": "finished"},
                "message_role": "system",
                "activation": "auto",
                "preempt": False,
                "reason": "",
                "meta": {},
                "idempotency_key": "finished-1",
            }
            pending_trigger = {
                **finished_trigger,
                "data": {"text": "pending"},
                "idempotency_key": "pending-after-commit",
            }
            h.store.append_many(
                [
                    (
                        "turn_started",
                        {
                            "role_id": "blacksmith",
                            "turn_id": "blacksmith:post",
                            "turn_seq": 1,
                            "trigger": finished_trigger,
                            "observation_seq": 0,
                            "required": False,
                            "meta": {},
                        },
                    ),
                    (
                        "role_patch_committed",
                        {
                            "role_id": "blacksmith",
                            "turn_id": "blacksmith:post",
                            "step": 0,
                            "patch": {},
                        },
                    ),
                    (
                        "activation_pending",
                        {
                            "role_id": "blacksmith",
                            "trigger": pending_trigger,
                            "observation_seq": 0,
                            "required": False,
                            "enqueued_at": 0.0,
                            "reason": "deferred",
                            "idempotency_key": "pending-after-commit",
                        },
                    ),
                ]
            )
            provider = CountingSpeak()
            h2 = await build_scenario(provider, save_dir=directory)
            await asyncio.wait_for(h2.pipeline.wait_idle(), timeout=2.0)
            self.assertEqual(provider.calls, 0)
            runtime = h2.pipeline.runtime.get_role_runtime("blacksmith")
            self.assertIsNotNone(runtime.pending)
            statuses = {
                turn.status for turn in h2.pipeline.recovery_report.turns
            }
            self.assertIn("started_postcommit", statuses)
            self.assertIn("pending", statuses)

    async def test_action_outbox_reports_and_resolves(self):
        """未落地动作进入对账报告，宿主标记后能从 outbox 消失。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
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
            h2 = await build_scenario(CountingSpeak(), save_dir=directory)
            await asyncio.wait_for(h2.pipeline.wait_idle(), timeout=2.0)
            self.assertEqual(
                [item.action_id for item in h2.pipeline.recovery_report.actions],
                ["blacksmith:1:action:0"],
            )
            h2.pipeline.resolve_action(
                "blacksmith",
                "blacksmith:1",
                "blacksmith:1:action:0",
                ok=False,
                reason="interrupted",
            )
            self.assertEqual(h2.pipeline.recovery_report.actions, ())
            self.assertEqual(outbox_actions(fold_action_outbox(h2.store.read())), [])


    async def test_usage_ledger_persists_and_aggregates(self):
        """usage 按回合落记录，重启后角色与会话合计仍可读。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = UsageSpeak()
            h = await build_scenario(provider, save_dir=directory)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "usage"},
                source_id="player",
            )
            self.assertEqual(
                result.steps[0].metrics["usage"]["total_tokens"], 8
            )
            snapshot = h.pipeline.usage_snapshot()
            self.assertEqual(snapshot["session"]["total_tokens"], 8)
            self.assertEqual(
                snapshot["roles"]["blacksmith"]["prompt_tokens"], 5
            )
            self.assertTrue(
                any(
                    record.kind == "turn_usage"
                    for record in h.store.read()
                )
            )
            await h.pipeline.close()
            h2 = await build_scenario(CountingSpeak(), save_dir=directory)
            await asyncio.wait_for(h2.pipeline.wait_idle(), timeout=2.0)
            restored = h2.pipeline.usage_snapshot()
            self.assertEqual(restored["session"]["total_tokens"], 8)

    async def test_usage_cost_cache_and_trace_are_queryable(self):
        """cost 由注入价格表计算，缓存命中率与 trace 记录可查询。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CachedUsageSpeak()
            h = await build_scenario(
                provider,
                save_dir=directory,
                usage_pricer=lambda model, usage: (
                    0.25 if model == "priced-model" else 0.0
                ),
            )
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "cost"},
                source_id="player",
                meta={"trace_id": "trace-usage-test"},
            )
            self.assertIsNotNone(result)
            snapshot = h.pipeline.usage_snapshot()
            self.assertEqual(snapshot["session"]["cost"], 0.25)
            self.assertEqual(
                snapshot["session"]["cache_read_tokens"], 4
            )
            self.assertEqual(snapshot["session"]["cache_hit_ratio"], 0.4)
            turn = snapshot["turns"][result.turn_id]
            self.assertEqual(turn["cost"], 0.25)
            self.assertEqual(turn["model"], "priced-model")
            usage_record = next(
                record
                for record in h.store.read()
                if record.kind == "turn_usage"
            )
            self.assertEqual(usage_record.data["model"], "priced-model")
            self.assertEqual(
                usage_record.data["trace_id"], "trace-usage-test"
            )
            traced = {
                record.kind
                for record in h.pipeline.trace_records("trace-usage-test")
            }
            self.assertIn("input_received", traced)
            self.assertIn("turn_started", traced)
            self.assertIn("turn_usage", traced)
            self.assertIn("turn_completed", traced)
            await h.pipeline.close()

    async def test_snapshot_exposes_recovery_and_usage(self):
        """快照同时给出恢复状态与用量，供观测面板读取。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(UsageSpeak(), save_dir=directory)
            await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "snapshot"},
                source_id="player",
            )
            await asyncio.wait_for(h.pipeline.wait_idle(), timeout=2.0)
            snapshot = h.pipeline.snapshot()
            self.assertTrue(snapshot["recovery"]["cache"])
            self.assertEqual(snapshot["recovery"]["incomplete_turns"], 0)
            self.assertEqual(snapshot["recovery"]["open_actions"], 0)
            self.assertEqual(
                snapshot["usage"]["session"]["total_tokens"], 8
            )
            await h.pipeline.close()

    async def test_meeting_turn_is_repaired_not_restarted(self):
        """带 meeting_id 的悬空 Turn 只修复并补偿，不重开为单角色回合。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            await h.pipeline.close()
            h.store.append(
                "turn_started",
                suspended_turn(
                    "blacksmith",
                    "blacksmith:meeting",
                    "meeting",
                    meta={"meeting_id": "m-1"},
                ),
            )
            provider = CountingSpeak()
            pipeline = Pipeline(
                llm_provider=provider,
                context_builder=ContextBuilder(),
                record_store=h.store,
                game_input=h.game,
                game_output=h.game,
            )
            compensations = []
            pipeline.events.on_event(
                CompensationNeeded, compensations.append
            )
            await pipeline.open_role(make_card("blacksmith"))
            await asyncio.wait_for(pipeline.wait_idle(), timeout=2.0)
            self.assertEqual(provider.calls, 0)
            self.assertEqual(
                [turn.status for turn in pipeline.recovery_report.turns],
                ["started_precommit"],
            )
            self.assertEqual(
                [item.kind for item in compensations],
                ["meeting_interrupted"],
            )


    async def test_action_recovery_coordinator_replays_and_resolves(self):
        """宿主协调器按回调重放未落地动作并登记结果。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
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
            h2 = await build_scenario(CountingSpeak(), save_dir=directory)
            await asyncio.wait_for(h2.pipeline.wait_idle(), timeout=2.0)
            seen = []

            async def replay(action):
                seen.append(action.action_id)
                return True, "replayed"

            coordinator = ActionRecoveryCoordinator(
                h2.pipeline, replay=replay
            )
            results = await coordinator.reconcile()
            self.assertEqual(seen, ["blacksmith:1:action:0"])
            self.assertTrue(results[0].ok)
            self.assertEqual(outbox_actions(fold_action_outbox(h2.store.read())), [])
