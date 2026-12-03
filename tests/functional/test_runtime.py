"""Runtime 机制测试：准入、调度、提交围栏、取消、关闭与流式输出。"""

import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from conversation.actions import Emote, Say
from conversation.role.context.builder import ContextBuilder
from conversation.role.context.sources import dialogue_sources
from conversation.role.store.record_store import JsonRecordStore, MemoryRecordStore
from conversation.role.types import (
    HistoryEntry,
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
    RolePatch,
    RoleUpdate,
    RuntimeCommands,
    TurnStarted,
    TurnToken,
)
from conversation.scheduler import Scheduler
from conversation.scheduler.causal import CausalPolicy
from conversation.scheduler.priority import PriorityRule
from conversation.scheduler.rules import CompositeRule
from conversation.turn_events import (
    ActivationDeferred,
    ActivationMerged,
    CancelTooLate,
    CompensationNeeded,
    EffectApplied,
    EffectDelivered,
    EffectDropped,
    EffectRejected,
    HistoryCommitted,
    OutputDispatched,
    OutputDispatchFailed,
    OutputQueued,
    PartialTurnCommitted,
    ResponseParsed,
    RoleClosed,
    TicketCanceled,
    TurnAborted,
    TurnCompleted,
    TurnSettled,
)
from conversation.types import (
    Activation,
    ActivationDecision,
    AdmissionTicket,
    Effect,
    EffectResult,
    EventStream,
    GameView,
    SlotState,
)
from outbound.output_port import ActionResult
from pipeline import Pipeline, install_preset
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


class GatedSpeak:
    """前两次请求都等待同一闸门，并返回递增台词。"""

    def __init__(self):
        """创建放行事件与调用计数。"""
        self.gate = asyncio.Event()
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """等待放行后返回递增台词。"""
        self.calls += 1
        number = self.calls
        await self.gate.wait()
        return LLMResponse(
            text=json.dumps(
                {"say": f"say{number}", "actions": []}, ensure_ascii=False
            )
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
                future,
            )
            await node.cancel("race_cancel")
            await asyncio.wait_for(node.wait_idle(), 1)
            self.assertTrue(future.done())
            self.assertIsNone(future.result())
            self.assertIsNone(node.current_ticket)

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
                future,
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
                old_future,
            )
            new_future, reason = await node._replace(
                Effect(
                    "game",
                    "blacksmith",
                    "perceive",
                    data={"text": "new"},
                    activation=Activation.FORCE,
                ),
                0,
            )
            self.assertEqual(reason, "replace_pending")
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
            self.assertIsNone(await asyncio.wait_for(second, timeout=1.0))
            await h.pipeline.wait_idle()
            await asyncio.sleep(0.05)

            self.assertEqual(provider.calls, 1)
            self.assertEqual(result.response.say, "say1")
            history = h.pipeline.get_role_history("blacksmith")
            self.assertEqual(
                [entry.kind for entry in history],
                ["observation", "observation", "dialogue"],
            )
            self.assertEqual(result.knowledge_upto, history[1].seq)
            self.assertGreater(history[2].seq, result.knowledge_upto)
            self.assertEqual(
                [event.reason for event in merged], ["knowledge_seen"]
            )
            api.close()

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
            self.assertIsNotNone(await asyncio.wait_for(first, timeout=1.0))
            receipt = await asyncio.wait_for(deferred, timeout=1.0)
            await h.pipeline.wait_idle()
            self.assertIsNone(receipt.turn_result)
            self.assertEqual(provider.calls, 1)
            self.assertEqual(
                [event.reason for event in merged], ["knowledge_seen"]
            )
            api.close()

    async def test_canceled_caller_does_not_cancel_required_pending(self):
        """调用方取消等待只取消回执，不撤销 FORCE/replace 的必跑 pending。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = GatedSpeak()
            h = await build_scenario(provider, save_dir=directory)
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
                    meta={"urgent": True},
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
                ["observation", "observation", "dialogue"],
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


class RuntimeAlwaysSpeak:
    """每次返回递增台词。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回一句话。"""
        self.calls += 1
        return LLMResponse(
            text=json.dumps(
                {"say": f"say{self.calls}", "actions": []}, ensure_ascii=False
            )
        )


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
            h = await build_scenario(RuntimeAlwaysSpeak(), save_dir=directory)
            order = []
            h.events.on_event(HistoryCommitted, lambda event: order.append("committed"))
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
                [("observation", "你好"), ("dialogue", "say1")],
            )
            self.assertEqual(
                h.pipeline.get_role_view("blacksmith").turn_count, 1
            )

    async def test_running_replacement_commits_old_before_new(self):
        """运行中顶替：旧 Turn 先提交，新意图等 settle 后再执行。"""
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
            await asyncio.sleep(0.05)
            second = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "second"},
                    source_id="player",
                    message_role="user",
                    meta={"urgent": True},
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
                    ("observation", "first"),
                    ("observation", "second"),
                    ("dialogue", "say1"),
                    ("dialogue", "say2"),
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
            await asyncio.sleep(0.05)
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
            self.assertEqual(result.response.say, "say1")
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
                "elder对你说：ambient",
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
            h = await build_scenario(RuntimeAlwaysSpeak(), save_dir=directory)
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
            h = await build_scenario(RuntimeAlwaysSpeak(), save_dir=directory)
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
                ["observation"],
            )

    async def test_response_parsed_payload_is_isolated_from_output(self):
        """观察者修改ResponseParsed载荷不能改写最终输出或历史。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(RuntimeAlwaysSpeak(), save_dir=directory)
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
            h = await build_scenario(RuntimeAlwaysSpeak(), save_dir=directory)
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
            h = await build_scenario(RuntimeAlwaysSpeak(), save_dir=directory)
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

    async def test_history_committed_patch_is_independent_snapshot(self):
        """提交事件中的 patch 是独立快照，观察者不能反向修改活角色历史。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(RuntimeAlwaysSpeak(), save_dir=directory)

            def mutate(event):
                """尝试修改事件 patch 的嵌套 payload。"""
                history_update = next(
                    update
                    for update in event.patch.updates
                    if update.field == "history"
                )
                history_update.value[-1].payload["text"] = "hacked"

            h.events.on_event(HistoryCommitted, mutate)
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
            h = await build_scenario(RuntimeAlwaysSpeak(), save_dir=directory)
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
            h = await build_scenario(RuntimeAlwaysSpeak(), save_dir=directory)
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
            h = await build_scenario(RuntimeAlwaysSpeak(), save_dir=directory)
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


class EffectsRuntimeAlwaysSpeak:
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
            h = await build_scenario(EffectsRuntimeAlwaysSpeak(), save_dir=directory)

            def rewrite(turn):
                """替换模型台词，并同步改写 RolePatch 与 RuntimeCommands。"""
                product = replace(
                    turn.product,
                    role_patch=RolePatch(
                        updates=(
                            RoleUpdate("history",
                                HistoryEntry(
                                    "dialogue",
                                    {"text": "提交前改写"},
                                    source_id=turn.role_id,
                                )
                            ),
                        )
                    ),
                    runtime=RuntimeCommands(say="提交前改写"),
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
            h = await build_scenario(EffectsRuntimeAlwaysSpeak(), save_dir=directory)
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
                    if entry.kind == "dialogue"
                ],
                [],
            )
            self.assertEqual(aborted[-1].reason, "precommit_rejected")

    async def test_card_update_effect_applies_whitelist(self):
        """update_card 由默认插件处理；生效字段经 EffectApplied.detail 观测。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(EffectsRuntimeAlwaysSpeak(), save_dir=directory)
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
        role_id=role_id,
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


class StreamingOutputTest(unittest.IsolatedAsyncioTestCase):
    """流式输出：提交前投影、最终去重与中断最小提交。"""

    def _build(self, provider, game: _StreamingGame) -> Pipeline:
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
        )
        install_preset(pipeline, preset="minimal")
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

    async def test_cancel_commits_already_streamed_say(self):
        """提交前取消时，已流出的台词写入最小历史并发布部分提交事实。"""
        game = _StreamingGame()
        pipeline = self._build(_HangingStreamProvider(), game)
        await pipeline.open_role(make_card("npc"))
        events = []
        pipeline.events.on_event(PartialTurnCommitted, events.append)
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
