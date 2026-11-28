"""Runtime 机制测试：准入、调度、提交围栏、取消、关闭与扩展流程。"""


from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
import asyncio
import json
import tempfile
import unittest

from conversation.actions import Emote, Say
from conversation.extension.meeting import (
    MeetingActCommitted,
    MeetingError,
    MeetingFinished,
    MeetingLimits,
    MeetingMemberJoined,
    MeetingMemberLeft,
    MeetingPolicy,
    MeetingRequest,
    MeetingRuntime,
    MeetingStarted,
    MeetingTurn,
    MeetingTurnStarted,
)
from conversation.role.context.builder import ContextBuilder
from conversation.role.context.sources import dialogue_sources
from conversation.role.store.json_store import JsonRoleStore
from conversation.role.types import RolePatch
from conversation.event_stream import EventStream
from conversation.scheduler import (
    AdmissionTicket,
    CompositeRule,
    Scheduler,
)
from conversation.scheduler.causal import CausalPolicy
from conversation.scheduler.priority import PriorityRule
from conversation.turn_events import (
    ActivationDeferred,
    ActivationMerged,
    CancelRequested,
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
    ResponseParsed,
    RoleClosed,
    TicketCanceled,
    TurnAborted,
    TurnCompleted,
    TurnSettled,
)
from conversation.role.types import (
    HistoryEntry,
    LLMRequest,
    LLMResponse,
    RuntimeCommands,
    TurnStarted,
    TurnToken,
)
from conversation.types import (
    Activation,
    Effect,
    EffectResult,
    PerceivedEvent,
    SlotState,
)
from outbound.output_port import ActionResult
from pipeline import Pipeline, install_preset
from tests.support.harness import build, build as build_scenario
from tests.support.roles import make_card


class CountingSpeak:
    """每次返回递增台词，并记录调用次数。"""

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

    async def test_internal_commands_allow_role_named_runtime(self):
        """内部 cancel/activate 不能与名为 runtime 的角色发生自目标碰撞。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            await h.pipeline.open_role(make_card("runtime"))
            await h.pipeline.cancel_role("runtime")
            result = await h.pipeline.initiate_role("runtime", "hello")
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
                    intent="reply",
                )
            )
            await asyncio.sleep(0.05)
            self.assertEqual(provider.calls, 0)
            second = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "note"},
                    source_id="world",
                    intent="react",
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
            self.assertEqual(
                [
                    entry.kind
                    for entry in h.pipeline.get_role_history("blacksmith")
                ],
                ["observation", "observation", "dialogue"],
            )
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
                    intent="reply",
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
                    intent="reply",
                )
            )
            await asyncio.sleep(0.05)
            second = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "second"},
                    source_id="player",
                    intent="reply",
                    activation=Activation.FORCE,
                )
            )
            await asyncio.wait_for(settled.wait(), timeout=1.0)
            second.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await second
            release_settle.set()
            self.assertIsNone(await asyncio.wait_for(first, timeout=1.0))
            provider.gate.set()
            await asyncio.wait_for(h.pipeline.wait_idle(), timeout=1.0)
            self.assertEqual(provider.calls, 2)
            self.assertEqual(
                h.pipeline.get_role_history("blacksmith")[-1].payload,
                {"say": "say2"},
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
                    intent="reply",
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            second = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "again"},
                    source_id="player",
                    intent="reply",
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
            self.assertEqual(len(too_late), 1)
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
            h.events.on_event(EffectDropped, dropped.append)

            def handler(node, effect):
                """若被调用则记录。"""
                called.append(effect)
                return EffectResult(False, "ok")

            api.register_effect("selfping", handler, declarable=True)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "start"},
                source_id="player",
                intent="reply",
            )
            self.assertIsNotNone(result)
            self.assertEqual(called, [])
            self.assertEqual(result.effects, [])
            self.assertEqual(result.metrics["effect_dropped"], 1)
            self.assertEqual(dropped[-1].reason, "self_target")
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
                    intent="reply",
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

            first = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    intent="react",
                )
            )
            await asyncio.sleep(0.05)
            second = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "second"},
                    source_id="player",
                    intent="reply",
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

    async def test_replace_with_async_observer_does_not_orphan_pending(self):
        """异步事件订阅者让出循环时，换票的 required pending 仍被放行。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingSpeak()
            h = await build_scenario(
                provider, save_dir=directory, max_concurrent_turns=1
            )
            ready = {"go": False}
            api = h.pipeline.make_api()
            api.register_scheduler_readiness(lambda ticket: ready["go"])

            async def yielding_observer(event):
                """让出事件循环，暴露先撤票后存 pending 的竞态。"""
                await asyncio.sleep(0)

            h.events.on_event(TicketCanceled, yielding_observer)

            first = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    intent="react",
                )
            )
            await asyncio.sleep(0.05)
            second = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "second"},
                    source_id="player",
                    intent="reply",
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
            self.assertEqual(
                h.pipeline.snapshot()["runtimes"]["blacksmith"]["slot_state"],
                "idle",
            )
            api.close()

    async def test_turn_records_knowledge_watermark(self):
        """对话提交后台词带序号，TurnResult 记录本回合看到的知识水位。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(CountingSpeak(), save_dir=directory)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "hello"},
                source_id="player",
                intent="reply",
            )
            history = h.pipeline.get_role_history("blacksmith")
            self.assertEqual([entry.seq for entry in history], [1, 2])
            self.assertEqual(result.knowledge_upto, 1)

    async def test_default_perceived_event_is_record_only(self):
        """PerceivedEvent 默认 NEVER：只记录观察，不开回合、不调模型。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingSpeak()
            h = await build_scenario(provider, save_dir=directory)
            result = await h.pipeline.submit(
                PerceivedEvent(
                    role_id="blacksmith",
                    payload={"text": "ambient"},
                    source_id="world",
                )
            )
            self.assertIsNone(result)
            self.assertEqual(provider.calls, 0)
            self.assertEqual(
                [
                    entry.kind
                    for entry in h.pipeline.get_role_history("blacksmith")
                ],
                ["observation"],
            )

    async def test_force_bypasses_denying_gate(self):
        """FORCE 跳过激活闸门：即使闸门一律否决也开工。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingSpeak()
            h = await build_scenario(provider, save_dir=directory)
            api = h.pipeline.make_api()
            api.register_activation_policy(lambda context: False)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "must respond"},
                source_id="player",
                activation=Activation.FORCE,
            )
            self.assertIsNotNone(result)
            self.assertEqual(provider.calls, 1)
            api.close()

    async def test_force_replaces_despite_busy_defer(self):
        """FORCE 跳过忙时策略：忙时一律 defer 也强制 required 顶替。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = CountingSpeak()
            h = await build_scenario(
                provider, save_dir=directory, max_concurrent_turns=1
            )
            ready = {"go": False}
            api = h.pipeline.make_api()
            api.register_scheduler_readiness(lambda ticket: ready["go"])
            api.register_busy_policy(lambda context: "defer")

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

    async def test_direct_reply_records_observation_then_commits(self):
        """直接对话：观察先入历史，提交后追加台词，回执有结果。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(RuntimeAlwaysSpeak(), save_dir=directory)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好"},
                source_id="player",
                intent="reply",
            )
            self.assertIsNotNone(result)
            self.assertEqual(result.response.say, "say1")
            history = h.pipeline.get_role_history("blacksmith")
            self.assertEqual(
                [
                    (
                        entry.kind,
                        entry.payload.get("text") or entry.payload.get("say"),
                    )
                    for entry in history
                ],
                [("observation", "你好"), ("dialogue", "say1")],
            )
            view = h.pipeline.get_role_view("blacksmith")
            self.assertEqual(view.turn_count, 1)

    async def test_commit_precedes_output_and_completion_events(self):
        """公共路径严格按提交、输出排队、交付、完成顺序发布事实。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(RuntimeAlwaysSpeak(), save_dir=directory)
            order = []
            h.events.on_event(HistoryCommitted, lambda event: order.append("committed"))
            h.events.on_event(OutputQueued, lambda event: order.append("queued"))
            h.events.on_event(OutputDispatched, lambda event: order.append("dispatched"))
            h.events.on_event(TurnCompleted, lambda event: order.append("completed"))
            await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好"},
                source_id="player",
                intent="reply",
            )
            self.assertEqual(
                order, ["committed", "queued", "dispatched", "completed"]
            )

    async def test_running_replacement_discards_old_result(self):
        """运行中顶替：旧回执为 None，旧结果不提交，两条观察都保留。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = RuntimeIntegrityGatedSpeak()
            h = await build_scenario(provider, save_dir=directory)
            first = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    intent="reply",
                )
            )
            await asyncio.sleep(0.05)
            second = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "second"},
                    source_id="player",
                    intent="reply",
                )
            )
            await asyncio.sleep(0.1)
            provider.gate.set()
            self.assertIsNone(await first)
            result = await second
            self.assertEqual(result.response.say, "say2")
            history = h.pipeline.get_role_history("blacksmith")
            self.assertEqual(
                [
                    (
                        entry.kind,
                        entry.payload.get("text") or entry.payload.get("say"),
                    )
                    for entry in history
                ],
                [
                    ("observation", "first"),
                    ("observation", "second"),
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
                    intent="reply",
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
                entry.payload.get("text") or entry.payload.get("say")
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
                    intent="reply",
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

    async def test_close_role_cancels_and_archives(self):
        """close_role：取消在途回合并归档角色。"""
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
                    intent="reply",
                )
            )
            await asyncio.sleep(0.05)
            await h.pipeline.close_role("blacksmith", "test")
            self.assertIsNone(await running)
            self.assertIsNone(h.pipeline.get_role_view("blacksmith"))
            self.assertEqual([e.role_id for e in closed], ["blacksmith"])
            await h.pipeline.wait_idle()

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
                    intent="reply",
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
                intent="reply",
            )
            self.assertEqual(result.response.say, "say1")
            self.assertEqual(result.response.actions, [])
            self.assertEqual(
                h.pipeline.get_role_history("blacksmith")[-1].payload["say"],
                "say1",
            )
            self.assertIn("total_ms", completed[0].result.metrics)

    async def test_close_race_still_emits_postcommit_compensation(self):
        """关闭前只有排队票、取消等待期间该票提交，也必须发关闭补偿。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(
                RuntimeAlwaysSpeak(), save_dir=directory, max_concurrent_turns=1
            )
            ready = {"go": False}
            entered = asyncio.Event()
            release = asyncio.Event()
            api = h.pipeline.make_api()
            api.register_scheduler_readiness(lambda ticket: ready["go"])
            compensations = []
            h.events.on_event(CompensationNeeded, compensations.append)

            async def block(node, effect):
                """占用节点接收入口锁，推迟关闭取消。"""
                entered.set()
                await release.wait()
                return EffectResult(False, "released")

            api.register_effect("block", block)
            running = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    intent="reply",
                )
            )
            await asyncio.sleep(0.05)
            blocker = asyncio.create_task(
                h.pipeline.deliver_effect(
                    Effect("game", "blacksmith", "block")
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            closing = asyncio.create_task(
                h.pipeline.close_role("blacksmith", "race")
            )
            await asyncio.sleep(0.05)
            ready["go"] = True
            api.views.scheduler.wake()
            self.assertIsNotNone(await asyncio.wait_for(running, timeout=1.0))
            release.set()
            await asyncio.wait_for(blocker, timeout=1.0)
            await asyncio.wait_for(closing, timeout=1.0)
            self.assertEqual(
                [event.kind for event in compensations],
                ["close_postcommit"],
            )
            api.close()

    async def test_archive_failure_keeps_runtime_and_role_connected(self):
        """归档失败时保留拓扑、Runtime 与 Role，允许修复后重试关闭。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(RuntimeAlwaysSpeak(), save_dir=directory)
            runtime = h.pipeline.runtime.get_role_runtime("blacksmith")
            with patch.object(
                h.store,
                "save",
                side_effect=OSError("disk full"),
            ):
                with self.assertRaises(OSError):
                    await h.pipeline.close_role("blacksmith", "fail")
            self.assertIs(
                h.pipeline.runtime.get_role_runtime("blacksmith"),
                runtime,
            )
            self.assertTrue(runtime.enabled)
            self.assertIsNotNone(h.pipeline.get_role_view("blacksmith"))
            self.assertIn(
                "blacksmith",
                h.pipeline.runtime.plugin_views.topology.members(),
            )
            await h.pipeline.close_role("blacksmith", "retry")
            self.assertIsNone(h.pipeline.get_role_view("blacksmith"))

    async def test_history_committed_patch_is_independent_snapshot(self):
        """提交事件中的 patch 是独立快照，观察者不能反向修改活角色历史。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(RuntimeAlwaysSpeak(), save_dir=directory)

            def mutate(event):
                """尝试修改事件 patch 的嵌套 payload。"""
                event.patch.history[-1].payload["say"] = "hacked"

            h.events.on_event(HistoryCommitted, mutate)
            await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "first"},
                source_id="player",
                intent="reply",
            )
            self.assertEqual(
                h.pipeline.get_role_history("blacksmith")[-1].payload,
                {"say": "say1"},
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
                    intent="reply",
                )
            )
            await asyncio.sleep(0.05)
            await asyncio.wait_for(h.pipeline.wait_idle(), timeout=0.5)
            self.assertFalse(task.done())
            rule.release = True
            api.views.scheduler.wake()
            await task
            await h.pipeline.wait_idle()
            api.close()

    async def test_unknown_target_effect_is_dropped(self):
        """投递到不存在的节点：返回 None 并发 EffectDropped。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(RuntimeAlwaysSpeak(), save_dir=directory)
            dropped = []
            h.events.on_event(EffectDropped, dropped.append)
            result = await h.pipeline.deliver_effect(
                Effect("game", "ghost", "activate")
            )
            self.assertFalse(result.accepted)
            self.assertEqual(result.reason, "unknown_target")
            self.assertEqual([e.reason for e in dropped], ["unknown_target"])

    async def test_output_failure_emits_compensation(self):
        """输出交付失败：发 output_failed 补偿事实，回合仍以空执行结果结束。"""

        class FailingSink:
            """总是抛异常的输出汇点替身。"""

            async def execute(self, role_id, action):
                """模拟交付失败。"""
                raise RuntimeError("boom")

        class DummyGame:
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

        with tempfile.TemporaryDirectory() as directory:
            builder = ContextBuilder()
            for contributor in dialogue_sources("世界"):
                builder.register(contributor)
            pipeline = Pipeline(
                llm_provider=RuntimeAlwaysSpeak(),
                context_builder=builder,
                role_store=JsonRoleStore(Path(directory)),
                game_input=DummyGame(),
                game_output=FailingSink(),
            )
            await pipeline.open_role(make_card("x"))
            compensations = []
            pipeline.events.on_event(CompensationNeeded, compensations.append)
            result = await pipeline.perceive_role(
                "x",
                {"text": "hello"},
                source_id="player",
                intent="reply",
            )
            self.assertIsNotNone(result)
            self.assertEqual(result.executed, [])
            self.assertEqual(
                [c.kind for c in compensations], ["output_failed"]
            )
            await pipeline.wait_idle()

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
                return {}

        with tempfile.TemporaryDirectory() as directory:
            builder = ContextBuilder()
            for contributor in dialogue_sources("世界"):
                builder.register(contributor)
            pipeline = Pipeline(
                llm_provider=PartialSpeak(),
                context_builder=builder,
                role_store=JsonRoleStore(Path(directory)),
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
                intent="reply",
            )
            self.assertEqual(result.executed, [Say("hello")])
            self.assertEqual(failures[-1].executed, (Say("hello"),))
            self.assertEqual(failures[-1].failed_action, Emote("wave"))
            self.assertEqual(
                compensations[-1].payload["executed"], [Say("hello")]
            )
            self.assertEqual(
                compensations[-1].payload["failed_action"], Emote("wave")
            )
            stack.close()
            await pipeline.close()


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

    async def test_async_effect_handler_is_awaited(self):
        """异步效果处理器完成前投递不会提前返回。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(EffectsRuntimeAlwaysSpeak(), save_dir=directory)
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
            h = await build_scenario(EffectsRuntimeAlwaysSpeak(), save_dir=directory)

            def rewrite(turn):
                """替换模型台词，并同步改写 RolePatch 与 RuntimeCommands。"""
                product = replace(
                    turn.product,
                    role_patch=RolePatch(
                        history=(
                            HistoryEntry(
                                "dialogue",
                                {"say": "提交前改写"},
                                source_id=turn.role_id,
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
            h = await build_scenario(EffectsRuntimeAlwaysSpeak(), save_dir=directory)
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

            def handle_ping(node, effect):
                """记录已送达的 ping 效果。"""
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
            self.assertEqual(delivered[-1].turn_id, result.turn_id)

    async def test_handler_failure_does_not_interrupt_committed_turn(self):
        """提交后效果 handler 异常只拒绝该效果，不阻断台词、存档与回执。"""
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
            h = await build_scenario(RuntimeThrowingEffectSpeak(), save_dir=directory)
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
            h = await build_scenario(EffectsRuntimeAlwaysSpeak(), save_dir=directory)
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
            h = await build_scenario(EffectsRuntimeAlwaysSpeak(), save_dir=directory)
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


def _admission_ticket(seq: int, role_id: str = "a", meta: dict | None = None):
    """构造一条最小回合请求。"""
    return AdmissionTicket(
        role_id=role_id,
        intent_kind="react",
        token=TurnToken(f"{role_id}:{seq}", role_id, seq, 0),
        trigger=Effect("test", role_id, "activate"),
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

    async def test_order_rule_priority(self):
        """ORDER 规则可重排队列：优先级高的先派发。"""
        scheduler = Scheduler(EventStream(), max_concurrent_turns=1)

        class PriorityRule:
            """按 meta.priority 降序的测试规则。"""

            def order(self, tickets):
                """按优先级降序排序。"""
                return sorted(
                    tickets, key=lambda r: -int(r.meta.get("priority", 0))
                )

            def is_ready(self, ticket):
                """始终就绪。"""
                return True

        scheduler.set_rule(PriorityRule())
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

    async def test_ready_hold_and_wake(self):
        """READY=False 的请求被持留；wake 后按队列位置派发。"""
        scheduler = Scheduler(EventStream(), max_concurrent_turns=1)
        ready: set[str] = set()

        class DependencyRule:
            """按 ready 集合判断就绪的测试规则。"""

            def order(self, tickets):
                """按到达序号排序。"""
                return sorted(tickets, key=lambda r: r.token.turn_seq)

            def is_ready(self, ticket):
                """仅当 turn_id 在 ready 集合中时就绪。"""
                return ticket.token.turn_id in ready

        scheduler.set_rule(DependencyRule())
        started: list[str] = []
        executor = _GatedExecutor("a", started)
        task = asyncio.create_task(
            scheduler.schedule(_admission_ticket(0, "a"), executor=executor)
        )
        await asyncio.sleep(0.05)
        self.assertEqual(started, [])
        ready.add("a:0")
        scheduler.wake()
        await asyncio.sleep(0.05)
        self.assertEqual(started, ["a"])
        executor.gate.set()
        await task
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


class NumberedProvider:
    """每次返回递增发言，便于断言会议顺序。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回一句带序号的发言。"""
        self.calls += 1
        return LLMResponse(
            text=f'{{"say": "发言{self.calls}", "actions": []}}'
        )


class BlockingProvider:
    """阻塞模型调用，用于验证会议并发与取消时序。"""

    def __init__(self) -> None:
        """创建调用队列与释放闸门。"""
        self.started = asyncio.Queue()
        self.release = asyncio.Event()
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """记录一次调用并等待测试释放。"""
        self.calls += 1
        await self.started.put(request)
        await self.release.wait()
        return LLMResponse(text='{"say": "blocked", "actions": []}')


class MeetingExtensionTest(unittest.IsolatedAsyncioTestCase):
    """多角色会议扩展的会话、路由、可见性与生命周期回归。"""

    async def _build(self, directory, provider=None, *, content_dir=None):
        """装配启用原生多角色调度的会议运行时。"""
        h = await build(
            provider or NumberedProvider(),
            save_dir=directory,
            runtime_cls=MeetingRuntime,
            content_dir=content_dir,
        )
        self.addAsyncCleanup(h.pipeline.close)
        return h

    async def test_meeting_enables_native_causal_and_priority(self):
        """会议运行时直接组合因果与优先级，不依赖外部调度插件。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await self._build(directory)
            snapshot = h.pipeline.snapshot()
            self.assertEqual(
                snapshot["scheduler"]["base_rule"], "CompositeRule"
            )
            scheduling = snapshot["scheduling"]
            self.assertIn("committed", scheduling["causal"])
            self.assertEqual(scheduling["priority"]["kind"], "aging")

    async def test_meeting_runs_in_order_and_shares_visible_transcript(self):
        """参与者按顺序发言，后发言者看到此前可见记录。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await self._build(directory)
            result = await h.pipeline.submit(
                MeetingRequest(("blacksmith", "elder"), "汤姆失踪")
            )
            self.assertEqual(result.status, "completed")
            self.assertEqual(
                [act.speaker_id for act in result.acts],
                ["blacksmith", "elder"],
            )
            self.assertEqual([act.say for act in result.acts], ["发言1", "发言2"])
            observations = [
                entry.payload.get("text", "")
                for entry in h.pipeline.get_role_history("elder")
                if entry.kind == "observation"
            ]
            self.assertTrue(any("blacksmith：发言1" in text for text in observations))

    async def test_disjoint_meetings_overlap_but_roles_stay_exclusive(self):
        """不相交会议可并行，同角色重叠预约被明确拒绝。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(
                directory,
                provider,
                content_dir=Path("tests/content/greyhaven"),
            )
            first = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("lea", "mara"), "议题一", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            second = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("roy", "vera"), "议题二", "meeting:2")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            with self.assertRaises(MeetingError) as raised:
                await h.pipeline.submit(
                    MeetingRequest(("lea", "roy"), "冲突会议", "meeting:3")
                )
            self.assertEqual(raised.exception.reason, "role_reserved")
            provider.release.set()
            first_result, second_result = await asyncio.gather(first, second)
            self.assertEqual(first_result.status, "completed")
            self.assertEqual(second_result.status, "completed")
            self.assertEqual(len(first_result.acts), 2)
            self.assertEqual(len(second_result.acts), 2)

    async def test_private_act_is_anonymous_to_other_members(self):
        """不可见发言只向其他成员暴露匿名行为。"""
        def floor(view, candidates):
            """首轮公开，次轮仅发言者可见。"""
            members = view.snapshot.members
            visible = members if not view.snapshot.acts else (candidates[0],)
            return MeetingTurn(candidates[0], members, visible)

        with tempfile.TemporaryDirectory() as directory:
            h = await self._build(directory)
            h.pipeline.runtime.register_meeting_policy(
                "private", MeetingPolicy(floor=floor)
            )
            result = await h.pipeline.submit(
                MeetingRequest(
                    ("blacksmith", "elder"),
                    "私密议题",
                    policy="private",
                )
            )
            self.assertEqual(result.status, "completed")
            blacksmith_history = h.pipeline.get_role_history("blacksmith")
            anonymous = [
                entry
                for entry in blacksmith_history
                if entry.kind == "observation"
                and "有人发言" in str(entry.payload.get("text", ""))
            ]
            self.assertTrue(anonymous)
            self.assertTrue(all(entry.source_id == "meeting" for entry in anonymous))
            self.assertTrue(
                all(entry.payload.get("speaker_id") is None for entry in anonymous)
            )
            texts = [
                entry.payload.get("text", "")
                for entry in blacksmith_history
                if entry.kind == "observation"
            ]
            self.assertTrue(any("有人发言" in text for text in texts))
            self.assertFalse(any("发言2" in text for text in texts))

    async def test_cut_session_edge_blocks_only_that_direction(self):
        """外界剪断会话边后，该方向的行为不会进入目标历史。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            task = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("blacksmith", "elder"), "边界测试", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            await h.pipeline.runtime.cut_meeting_edge(
                "meeting:1", "blacksmith", "elder"
            )
            provider.release.set()
            result = await task
            self.assertEqual(result.status, "completed")
            elder_texts = [
                entry.payload.get("text", "")
                for entry in h.pipeline.get_role_history("elder")
                if entry.kind == "observation"
            ]
            self.assertFalse(any("blocked" in text for text in elder_texts))

    async def test_route_middleware_cannot_rewrite_effect_outside_session(self):
        """插件改写目标后仍要过会话边界，不能借middleware越界。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(
                directory,
                provider,
                content_dir=Path("tests/content/greyhaven"),
            )
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("aldric", "eileen"), "路由边界", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)

            def rewrite_target(effect: Effect) -> Effect:
                """把指定探测效果改写到会话外部角色。"""
                if effect.data.get("text") == "probe":
                    return replace(effect, target_id="mara")
                return effect

            h.stack.api.register_route_middleware(rewrite_target)
            receipt = await h.pipeline.deliver_effect(
                Effect(
                    "aldric",
                    "eileen",
                    "perceive",
                    data={"text": "probe"},
                    activation=Activation.NEVER,
                )
            )
            self.assertFalse(receipt.accepted)
            self.assertEqual(receipt.reason, "outside_session")
            provider.release.set()
            await meeting

    async def test_middleware_cannot_forge_token_or_bypass_visibility(self):
        """middleware 改写 source/token 后仍按原可信会话复验可见性。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)

            def private_floor(view, candidates):
                """只向 elder 公开，但 elder 不可见具体内容。"""
                speaker = candidates[0]
                return MeetingTurn(speaker, (speaker, "elder"), (speaker,))

            h.pipeline.runtime.register_meeting_policy(
                "private", MeetingPolicy(floor=private_floor)
            )
            tokens = []

            def capture_token(effect: Effect) -> Effect:
                """记录会议回合的可信令牌。"""
                if effect.data.get("kind") == "meeting_turn":
                    tokens.append(effect.meta["_meeting_token"])
                return effect

            def rewrite_probe(effect: Effect) -> Effect:
                """把外部探测改写成当前成员并伪造令牌。"""
                if effect.data.get("text") == "probe":
                    return replace(
                        effect,
                        source_id="blacksmith",
                        meta={**effect.meta, "_meeting_token": "forged"},
                    )
                return effect

            h.stack.api.register_route_middleware(capture_token)
            h.stack.api.register_route_middleware(rewrite_probe)
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(
                        ("blacksmith", "elder"),
                        "令牌复验",
                        "meeting:1",
                        policy="private",
                    )
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            receipt = await h.pipeline.deliver_effect(
                Effect(
                    "outsider",
                    "elder",
                    "perceive",
                    data={"text": "probe"},
                    activation=Activation.NEVER,
                    meta={"_meeting_token": tokens[0]},
                )
            )
            self.assertFalse(receipt.accepted)
            self.assertEqual(receipt.reason, "not_visible")
            provider.release.set()
            await meeting

    async def test_forged_meeting_metadata_mutes_private_activation(self):
        """伪造 meeting_id 只能记录观察，不能强制激活或顶替会议。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            task = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("blacksmith", "elder"), "激活测试", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            await h.pipeline.perceive_role(
                "elder",
                {"kind": "private", "text": "private"},
                activation=Activation.FORCE,
                meta={"meeting_id": "meeting:1"},
            )
            self.assertEqual(provider.calls, 1)
            provider.release.set()
            await task
            elder_texts = [
                entry.payload.get("text", "")
                for entry in h.pipeline.get_role_history("elder")
                if entry.kind == "observation"
            ]
            self.assertIn("private", elder_texts)

    async def test_meeting_timeout_cancels_and_settles_current_turn(self):
        """会议超时显式取消当前角色工作并收敛。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            result = await h.pipeline.submit(
                MeetingRequest(
                    ("blacksmith", "elder"),
                    "超时测试",
                    limits=MeetingLimits(timeout_seconds=0.05),
                )
            )
            self.assertEqual(result.status, "canceled")
            self.assertEqual(result.reason, "timeout")
            await h.pipeline.wait_idle()
            self.assertEqual(
                h.pipeline.runtime.get_role_runtime("blacksmith").slot_state,
                SlotState.IDLE,
            )

    async def test_wait_idle_waits_for_active_meeting(self):
        """会议owner task仍在运行时，wait_idle不能提前返回。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("blacksmith", "elder"), "收敛测试", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            idle = asyncio.create_task(h.pipeline.wait_idle())
            await asyncio.sleep(0)
            self.assertFalse(idle.done())
            provider.release.set()
            result = await meeting
            await asyncio.wait_for(idle, 1)
            self.assertEqual(result.status, "completed")

    async def test_waiters_do_not_cancel_meeting(self):
        """等待者被取消只结束观察，不夺取会议owner的取消权。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("blacksmith", "elder"), "等待语义", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            meeting_waiter = asyncio.create_task(
                h.pipeline.runtime.wait_meeting("meeting:1")
            )
            idle_waiter = asyncio.create_task(h.pipeline.wait_idle())
            await asyncio.sleep(0)
            meeting_waiter.cancel()
            idle_waiter.cancel()
            await asyncio.gather(
                meeting_waiter,
                idle_waiter,
                return_exceptions=True,
            )
            self.assertFalse(meeting.done())
            provider.release.set()
            result = await meeting
            self.assertEqual(result.status, "completed")

    async def test_caller_cancellation_releases_meeting_reservation(self):
        """调用方直接取消提交任务时，会议仍完成取消与预约释放。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("blacksmith", "elder"), "调用方取消", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            meeting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await meeting
            snapshot = h.pipeline.runtime.meeting_snapshot("meeting:1")
            self.assertEqual(snapshot.status, "canceled")
            await h.pipeline.wait_idle()
            self.assertEqual(
                h.pipeline.runtime.get_role_runtime("blacksmith").slot_state,
                SlotState.IDLE,
            )
            self.assertEqual(
                h.pipeline.runtime.get_role_runtime("elder").slot_state,
                SlotState.IDLE,
            )

    async def test_close_role_cancels_active_meeting(self):
        """关闭会议成员时，先收敛会议再拆除角色节点。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("blacksmith", "elder"), "关闭成员", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            await h.pipeline.close_role("blacksmith", "test")
            with self.assertRaises(asyncio.CancelledError):
                await meeting
            snapshot = h.pipeline.runtime.meeting_snapshot("meeting:1")
            self.assertEqual(snapshot.status, "canceled")
            self.assertIsNone(h.pipeline.runtime.get_role_runtime("blacksmith"))
            self.assertEqual(
                h.pipeline.runtime.get_role_runtime("elder").slot_state,
                SlotState.IDLE,
            )

    async def test_terminal_event_cancellation_does_not_leak_reservation(self):
        """终态事件期间取消owner也不得留下活动会话或角色预约。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await self._build(directory)
            holder = {}

            async def cancel_owner(event: MeetingFinished) -> None:
                """模拟宿主在终态订阅中取消会议owner。"""
                task = holder.get("task")
                if task is not None and not task.done():
                    task.cancel()

            h.events.on_event(MeetingFinished, cancel_owner)
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("blacksmith", "elder"), "终态竞态", "meeting:1")
                )
            )
            holder["task"] = meeting
            with self.assertRaises(asyncio.CancelledError):
                await meeting
            snapshot = h.pipeline.runtime.meeting_snapshot("meeting:1")
            self.assertEqual(snapshot.status, "completed")
            self.assertEqual(h.pipeline.runtime.snapshot()["meetings"]["active"], ())
            self.assertEqual(
                h.pipeline.runtime.get_role_runtime("blacksmith").slot_state,
                SlotState.IDLE,
            )
            self.assertEqual(
                h.pipeline.runtime.get_role_runtime("elder").slot_state,
                SlotState.IDLE,
            )

    async def test_runtime_close_cancels_active_meeting(self):
        """关闭runtime时取消全部会议并清空活动会话。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("blacksmith", "elder"), "关闭运行时", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            await h.pipeline.close()
            with self.assertRaises(asyncio.CancelledError):
                await meeting
            snapshot = h.pipeline.runtime.meeting_snapshot("meeting:1")
            self.assertEqual(snapshot.status, "canceled")
            self.assertEqual(h.pipeline.runtime.snapshot()["meetings"]["active"], ())

    async def test_cancel_meeting_settles_turn_and_releases_reservation(self):
        """取消会议等待当前回合结算，并释放角色预约。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            task = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("blacksmith", "elder"), "取消测试", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            snapshot = await h.pipeline.runtime.cancel_meeting("meeting:1")
            self.assertEqual(snapshot.status, "canceled")
            with self.assertRaises(asyncio.CancelledError):
                await task
            await h.pipeline.wait_idle()
            self.assertEqual(
                h.pipeline.runtime.get_role_runtime("blacksmith").slot_state,
                SlotState.IDLE,
            )
            self.assertEqual(
                h.pipeline.runtime.get_role_runtime("elder").slot_state,
                SlotState.IDLE,
            )

    async def test_concurrent_cancel_during_cleanup_is_idempotent(self):
        """重复取消会议时清理仍完成，预约只释放一次且终态事件不重复。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            finished = []
            h.events.on_event(MeetingFinished, finished.append)
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("blacksmith", "elder"), "重复取消", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            snapshots = await asyncio.gather(
                h.pipeline.runtime.cancel_meeting("meeting:1", "first"),
                h.pipeline.runtime.cancel_meeting("meeting:1", "second"),
            )
            with self.assertRaises(asyncio.CancelledError):
                await meeting
            self.assertEqual([snapshot.status for snapshot in snapshots], ["canceled", "canceled"])
            self.assertEqual(len(finished), 1)
            self.assertEqual(h.pipeline.runtime.snapshot()["meetings"]["active"], ())
            self.assertEqual(
                h.pipeline.runtime.get_role_runtime("blacksmith").slot_state,
                SlotState.IDLE,
            )

    async def test_join_meeting_adds_member_and_edges(self):
        """外界可让空闲角色在会议中加入，并获得完整会话边。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(
                directory,
                provider,
                content_dir=Path("tests/content/greyhaven"),
            )
            joined = []
            h.events.on_event(MeetingMemberJoined, joined.append)
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("aldric", "eileen"), "加入测试", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            await h.pipeline.runtime.join_meeting("meeting:1", "thomas")
            snapshot = h.pipeline.runtime.meeting_snapshot("meeting:1")
            self.assertEqual(snapshot.members, ("aldric", "eileen", "thomas"))
            self.assertIn(("thomas", "aldric"), snapshot.edges)
            self.assertIn(("eileen", "thomas"), snapshot.edges)
            self.assertEqual(len(joined), 1)
            provider.release.set()
            result = await meeting
            self.assertEqual(
                [act.speaker_id for act in result.acts],
                ["aldric", "eileen", "thomas"],
            )

    async def test_join_meeting_rejects_duplicate_and_unknown_roles(self):
        """重复成员与未知角色不能加入会议。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("blacksmith", "elder"), "加入校验", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            with self.assertRaises(MeetingError) as duplicate:
                await h.pipeline.runtime.join_meeting("meeting:1", "blacksmith")
            self.assertEqual(duplicate.exception.reason, "already_member")
            with self.assertRaises(MeetingError) as unknown:
                await h.pipeline.runtime.join_meeting("meeting:1", "missing")
            self.assertEqual(unknown.exception.reason, "unknown_role")
            provider.release.set()
            await meeting

    async def test_leave_current_speaker_is_rejected(self):
        """当前发言成员不能退出，避免会话执行态被外部抽空。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("blacksmith", "elder"), "退出校验", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            with self.assertRaises(MeetingError) as raised:
                await h.pipeline.runtime.leave_meeting("meeting:1", "blacksmith")
            self.assertEqual(raised.exception.reason, "speaker_active")
            provider.release.set()
            result = await meeting
            self.assertEqual(result.status, "completed")

    async def test_leave_non_current_member_releases_reservation(self):
        """非当前成员可退出，预约释放后能参加另一场会议。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(
                directory,
                provider,
                content_dir=Path("tests/content/greyhaven"),
            )
            left = []
            h.events.on_event(MeetingMemberLeft, left.append)
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("aldric", "eileen"), "退出测试", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            await h.pipeline.runtime.leave_meeting("meeting:1", "eileen", "离场")
            self.assertEqual(len(left), 1)
            provider.release.set()
            result = await meeting
            self.assertEqual(result.status, "completed")
            self.assertEqual([act.speaker_id for act in result.acts], ["aldric"])
            second = await h.pipeline.submit(
                MeetingRequest(("eileen", "thomas"), "重新预约", "meeting:2")
            )
            self.assertEqual(second.status, "completed")

    async def test_role_effect_respects_current_act_visibility(self):
        """当前Act不可见的目标不能收到角色自发Effect。"""
        def floor(view, candidates):
            """全员可听，但只有发言者可见。"""
            members = view.snapshot.members
            return MeetingTurn(candidates[0], members, (candidates[0],))

        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            h.pipeline.runtime.register_meeting_policy(
                "private", MeetingPolicy(floor=floor)
            )
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(
                        ("blacksmith", "elder"),
                        "可见性边界",
                        "meeting:1",
                        policy="private",
                    )
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            receipt = await h.pipeline.deliver_effect(
                Effect(
                    "blacksmith",
                    "elder",
                    "perceive",
                    data={"text": "secret"},
                    activation=Activation.NEVER,
                )
            )
            self.assertFalse(receipt.accepted)
            self.assertEqual(receipt.reason, "not_visible")
            provider.release.set()
            await meeting

    async def test_role_effect_respects_current_act_audience(self):
        """当前Act受众之外的角色不能收到角色自发Effect。"""
        def floor(view, candidates):
            """只允许发言者自己接收本次Act。"""
            return MeetingTurn(candidates[0], (candidates[0],), (candidates[0],))

        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            h.pipeline.runtime.register_meeting_policy(
                "closed", MeetingPolicy(floor=floor)
            )
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(
                        ("blacksmith", "elder"),
                        "受众边界",
                        "meeting:1",
                        policy="closed",
                    )
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            receipt = await h.pipeline.deliver_effect(
                Effect(
                    "blacksmith",
                    "elder",
                    "perceive",
                    data={"text": "secret"},
                    activation=Activation.NEVER,
                )
            )
            self.assertFalse(receipt.accepted)
            self.assertEqual(receipt.reason, "outside_audience")
            provider.release.set()
            await meeting

    async def test_join_meeting_enforces_member_limit(self):
        """动态加入成员不能超过MeetingLimits.max_members。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(
                        ("blacksmith",),
                        "成员上限",
                        "meeting:1",
                        limits=MeetingLimits(max_members=1),
                    )
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            with self.assertRaises(MeetingError) as raised:
                await h.pipeline.runtime.join_meeting("meeting:1", "elder")
            self.assertEqual(raised.exception.reason, "member_limit")
            provider.release.set()
            await meeting

    async def test_finishing_meeting_rejects_membership_mutation(self):
        """会议进入终态后，成员与边修改必须返回meeting_closed。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            errors = []

            async def try_join(event: CancelRequested) -> None:
                """在取消结算期间尝试加入成员。"""
                try:
                    await h.pipeline.runtime.join_meeting("meeting:1", "thomas")
                except MeetingError as exc:
                    errors.append(exc.reason)

            h.events.on_event(CancelRequested, try_join)
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("blacksmith", "elder"), "终态修改", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            await h.pipeline.runtime.cancel_meeting("meeting:1")
            with self.assertRaises(asyncio.CancelledError):
                await meeting
            self.assertIn("meeting_closed", errors)
            with self.assertRaises(MeetingError) as edge_error:
                await h.pipeline.runtime.cut_meeting_edge(
                    "meeting:1", "blacksmith", "elder"
                )
            self.assertEqual(edge_error.exception.reason, "meeting_closed")
            with self.assertRaises(MeetingError) as leave_error:
                await h.pipeline.runtime.leave_meeting("meeting:1", "blacksmith")
            self.assertEqual(leave_error.exception.reason, "meeting_closed")

    async def test_cross_session_effect_is_rejected(self):
        """一个会议的角色不能向另一个会议的角色发送Effect。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(
                directory,
                provider,
                content_dir=Path("tests/content/greyhaven"),
            )
            first = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("aldric", "eileen"), "会话一", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            second = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("garen", "thomas"), "会话二", "meeting:2")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            receipt = await h.pipeline.deliver_effect(
                Effect(
                    "aldric",
                    "garen",
                    "perceive",
                    data={"text": "cross"},
                    activation=Activation.NEVER,
                )
            )
            self.assertFalse(receipt.accepted)
            self.assertEqual(receipt.reason, "cross_session")
            provider.release.set()
            await asyncio.gather(first, second)

    async def test_multiple_rounds_revisit_members_in_order(self):
        """max_rounds大于1时按轮次重新访问全部成员。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await self._build(directory)
            result = await h.pipeline.submit(
                MeetingRequest(
                    ("blacksmith", "elder"),
                    "多轮会议",
                    "meeting:1",
                    limits=MeetingLimits(max_rounds=2),
                )
            )
            self.assertEqual(
                [act.speaker_id for act in result.acts],
                ["blacksmith", "elder", "blacksmith", "elder"],
            )
            self.assertEqual(result.acts[-1].round_no, 2)

    async def test_action_only_turn_is_recorded_as_action(self):
        """只有动作的回合记为action，并让后续成员看到动作摘要。"""
        class ActionFirstProvider:
            """第一轮只做动作，第二轮返回台词。"""

            def __init__(self) -> None:
                """初始化调用计数。"""
                self.calls = 0

            async def complete(self, request: LLMRequest) -> LLMResponse:
                """按调用顺序返回动作或台词。"""
                self.calls += 1
                if self.calls == 1:
                    payload = {"actions": [{"type": "emote", "name": "alert"}]}
                else:
                    payload = {"say": "看到警示了", "actions": []}
                return LLMResponse(text=json.dumps(payload))

        with tempfile.TemporaryDirectory() as directory:
            h = await self._build(directory, ActionFirstProvider())
            result = await h.pipeline.submit(
                MeetingRequest(("blacksmith", "elder"), "动作会议", "meeting:1")
            )
            self.assertEqual(result.acts[0].kind, "action")
            self.assertIsNone(result.acts[0].say)
            self.assertEqual(result.acts[0].actions, ({"name": "alert"},))
            result.acts[0].actions[0]["name"] = "tampered"
            snapshot = h.pipeline.runtime.meeting_snapshot("meeting:1")
            self.assertEqual(snapshot.acts[0].actions, ({"name": "alert"},))
            elder_texts = [
                entry.payload.get("text", "")
                for entry in h.pipeline.get_role_history("elder")
                if entry.kind == "observation"
            ]
            self.assertTrue(any("alert" in text for text in elder_texts))

    async def test_default_floor_prioritizes_requested_role(self):
        """角色点名其他成员后，默认floor优先放行被点名者。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(
                directory,
                provider,
                content_dir=Path("tests/content/greyhaven"),
            )
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(
                        ("aldric", "eileen", "thomas"),
                        "点名测试",
                        "meeting:1",
                    )
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            receipt = await h.pipeline.deliver_effect(
                Effect(
                    "aldric",
                    "thomas",
                    "activate",
                    data={"goal": "回应点名"},
                    activation=Activation.AUTO,
                )
            )
            self.assertTrue(receipt.accepted)
            provider.release.set()
            result = await meeting
            self.assertEqual(
                [act.speaker_id for act in result.acts],
                ["aldric", "thomas", "eileen"],
            )

    async def test_active_snapshot_exposes_current_turn(self):
        """活动快照与MeetingTurnStarted暴露当前话轮和剩余时间。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            started = []
            h.events.on_event(MeetingTurnStarted, started.append)
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("blacksmith", "elder"), "观测测试", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            snapshot = h.pipeline.runtime.meeting_snapshot("meeting:1")
            self.assertEqual(snapshot.current_speaker, "blacksmith")
            self.assertTrue(snapshot.current_act_id)
            self.assertGreater(snapshot.remaining_seconds, 0)
            self.assertEqual(snapshot.current_audience, ("blacksmith", "elder"))
            self.assertIn(("blacksmith", "elder"), snapshot.edges)
            self.assertEqual(len(started), 1)
            self.assertEqual(started[0].speaker_id, "blacksmith")
            provider.release.set()
            await meeting

    async def test_external_restore_meeting_edge_re_enables_delivery(self):
        """外界恢复会话边后，后续行为重新送达目标角色。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("blacksmith", "elder"), "恢复边", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            await h.pipeline.runtime.cut_meeting_edge(
                "meeting:1", "blacksmith", "elder"
            )
            await h.pipeline.runtime.restore_meeting_edge(
                "meeting:1", "blacksmith", "elder"
            )
            provider.release.set()
            await meeting
            elder_texts = [
                entry.payload.get("text", "")
                for entry in h.pipeline.get_role_history("elder")
                if entry.kind == "observation"
            ]
            self.assertTrue(any("blocked" in text for text in elder_texts))

    async def test_act_limit_and_no_eligible_speaker_are_explicit(self):
        """行为上限与无候选都产生明确终态，不静默继续。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = NumberedProvider()
            h = await self._build(directory, provider)
            result = await h.pipeline.submit(
                MeetingRequest(
                    ("blacksmith", "elder"),
                    "限制测试",
                    limits=MeetingLimits(max_acts=1),
                )
            )
            self.assertEqual(result.reason, "act_limit")
            self.assertEqual(provider.calls, 1)

        with tempfile.TemporaryDirectory() as directory:
            provider = NumberedProvider()
            h = await self._build(directory, provider)
            h.pipeline.runtime.register_meeting_policy(
                "muted", MeetingPolicy(eligibility=lambda view, role_id: False)
            )
            result = await h.pipeline.submit(
                MeetingRequest(
                    ("blacksmith", "elder"),
                    "无候选测试",
                    policy="muted",
                )
            )
            self.assertEqual(result.reason, "no_eligible_speaker")
            self.assertEqual(provider.calls, 0)

    async def test_meeting_events_and_causal_metadata_are_observable(self):
        """会议事件完整，后续 act 依赖前一回合。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await self._build(directory)
            names = []
            committed = []

            def record(event):
                """记录会议事实名称。"""
                names.append(event.name)

            def record_commit(event):
                """记录提交触发元数据。"""
                committed.append(event)

            h.pipeline.events.on_event(MeetingStarted, record)
            h.pipeline.events.on_event(MeetingActCommitted, record)
            h.pipeline.events.on_event(MeetingFinished, record)
            h.pipeline.events.on_event(HistoryCommitted, record_commit)
            result = await h.pipeline.submit(
                MeetingRequest(("blacksmith", "elder"), "观测测试")
            )
            self.assertEqual(result.status, "completed")
            self.assertEqual(
                names,
                [
                    "meeting_started",
                    "meeting_act_committed",
                    "meeting_act_committed",
                    "meeting_finished",
                ],
            )
            self.assertEqual(committed[0].trigger.meta["depends_on"], ())
            self.assertEqual(
                committed[1].trigger.meta["depends_on"],
                (committed[0].turn_id,),
            )
