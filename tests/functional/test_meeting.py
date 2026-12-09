"""会议机制测试：会话、路由、可见性、成员与生命周期回归。

MeetingRuntime 是与 SingleRuntime 同级的主体会话运行时；本文件只覆盖会议机制，
单角色准入/调度/提交围栏回归在 test_runtime.py，业务故事在 scenarios/meeting*。
"""

import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from conversation.actions import Say
from conversation.meeting import (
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
from conversation.role.types import LLMRequest, LLMResponse
from conversation.turn_events import (
    CancelRequested,
    CompensationNeeded,
    RolePatchCommitted,
)
from conversation.types import Activation, Effect, SlotState
from outbound.output_port import ActionResult
from pipeline import Pipeline
from tests.support.fakes import NumberedProvider, suspended_turn
from tests.support.harness import build
from tests.support.roles import make_card


class ToolRoundProvider:
    """每个角色先发起一次工具调用，再给出最终发言。"""

    def __init__(self) -> None:
        """初始化全局调用计数。"""
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """奇数调用返回工具请求，偶数调用返回最终发言。"""
        self.calls += 1
        if self.calls % 2 == 1:
            payload = {
                "say": f"check{self.calls}",
                "actions": [],
                "tools": [{"name": "look", "arguments": {}}],
            }
        else:
            payload = {"say": f"final{self.calls}", "actions": []}
        return LLMResponse(text=json.dumps(payload, ensure_ascii=False))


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


class MeetingRuntimeTest(unittest.IsolatedAsyncioTestCase):
    """多角色会议的会话、路由、可见性与生命周期回归。"""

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


    async def test_concurrent_recovery_reports_unfinished_meetings_once(self):
        """并发首次对账不能重复写 meeting_recovered 或补偿同一会议。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await self._build(directory)
            runtime = h.pipeline.runtime
            store = h.pipeline.records
            for meeting_id in ("meeting:stale-1", "meeting:stale-2"):
                store.append(
                    "meeting_opened",
                    {"meeting_id": meeting_id, "topic": "stale"},
                )
            runtime._meetings_reconciled = False
            started = asyncio.Event()
            release = asyncio.Event()
            seen = []

            async def observe(event):
                """首个补偿事件阻塞，制造两个对账任务的交错窗口。"""
                seen.append(event.payload["meeting_id"])
                if len(seen) == 1:
                    started.set()
                    await release.wait()

            unsubscribe = h.pipeline.events.on_event(
                CompensationNeeded, observe
            )
            first = asyncio.create_task(runtime._ensure_recovered())
            await asyncio.wait_for(started.wait(), 1)
            second = asyncio.create_task(runtime._ensure_recovered())
            await asyncio.sleep(0)
            release.set()
            await asyncio.gather(first, second)
            unsubscribe()

            recovered = [
                record.data["meeting_id"]
                for record in store.read(kind="meeting_recovered")
            ]
            self.assertEqual(
                sorted(recovered),
                ["meeting:stale-1", "meeting:stale-2"],
            )
            self.assertEqual(
                sorted(seen),
                ["meeting:stale-1", "meeting:stale-2"],
            )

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
                if entry.lane == "user"
            ]
            self.assertFalse(any("blocked" in text for text in elder_texts))

    async def test_auto_meeting_ids_do_not_collide_after_restart(self):
        """重启后自动会议 id 从记录水位继续，历史 id 不能再被复用。"""
        with tempfile.TemporaryDirectory() as directory:
            first = await self._build(directory, NumberedProvider())
            first_result = await first.pipeline.submit(
                MeetingRequest(("blacksmith", "elder"), "第一场")
            )
            self.assertEqual(first_result.meeting_id, "meeting:1")
            await first.pipeline.close()

            second = await self._build(directory, NumberedProvider())
            second_result = await second.pipeline.submit(
                MeetingRequest(("blacksmith", "elder"), "第二场")
            )
            self.assertEqual(second_result.meeting_id, "meeting:2")
            with self.assertRaises(MeetingError) as reused:
                await second.pipeline.submit(
                    MeetingRequest(
                        ("blacksmith", "elder"), "重复", "meeting:1"
                    )
                )
            self.assertEqual(reused.exception.reason, "meeting_exists")
            replay = second.pipeline.runtime.meeting_record_snapshot("meeting:1")
            self.assertEqual(replay.topic, "第一场")

    async def test_cancel_finished_meeting_returns_isolated_snapshot(self):
        """对已终态会议幂等取消返回深拷贝，调用方修改不污染终态缓存。"""
        class ActionProvider:
            """每步附带一个动作，制造可变嵌套载荷。"""

            async def complete(self, request):
                """返回带 emote 动作的台词。"""
                return LLMResponse(
                    text='{"say": "话", "actions": [{"type": "emote", "name": "wave"}]}'
                )

        with tempfile.TemporaryDirectory() as directory:
            h = await self._build(directory, ActionProvider())
            result = await h.pipeline.submit(
                MeetingRequest(("blacksmith", "elder"), "终态", "meeting:1")
            )
            self.assertEqual(result.status, "completed")
            snapshot = await h.pipeline.runtime.cancel_meeting("meeting:1")
            self.assertTrue(snapshot.acts[0].actions)
            snapshot.acts[0].actions[0]["name"] = "hacked"
            again = h.pipeline.runtime.meeting_snapshot("meeting:1")
            self.assertEqual(again.acts[0].actions[0]["name"], "wave")

    async def test_cut_edge_blocks_anonymous_projection(self):
        """剪边后不可见 Act 的匿名投影也不得进入目标历史。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)

            def private_floor(view, candidates):
                """只对发言者本人可见，其他成员收匿名投影。"""
                if not candidates:
                    return None
                speaker = candidates[0]
                return MeetingTurn(
                    speaker, view.snapshot.members, (speaker,)
                )

            h.pipeline.runtime.register_meeting_policy(
                "private", MeetingPolicy(floor=private_floor)
            )
            task = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(
                        ("blacksmith", "elder"),
                        "匿名",
                        "meeting:1",
                        policy="private",
                    )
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
                if entry.lane == "user"
            ]
            self.assertFalse(any("blocked" in text for text in elder_texts))
            self.assertFalse(any("有人" in text for text in elder_texts))

    async def test_wait_idle_inside_owner_observer_does_not_livelock(self):
        """会议 owner 任务内的观察者调用 wait_idle 不自等活锁。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await self._build(directory)
            runtime = h.pipeline.runtime

            async def observer(event):
                """在 owner 任务内等待空闲。"""
                await asyncio.wait_for(runtime.wait_idle(), 2)

            h.events.on_event(MeetingTurnStarted, observer)
            result = await asyncio.wait_for(
                h.pipeline.submit(
                    MeetingRequest(("blacksmith", "elder"), "自等", "meeting:1")
                ),
                5,
            )
            self.assertEqual(result.status, "completed")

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
                if entry.lane == "user"
            ]
            self.assertIn("private", elder_texts)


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
            idle.cancel()
            await asyncio.gather(idle, return_exceptions=True)
            self.assertFalse(meeting.done())
            idle = asyncio.create_task(h.pipeline.wait_idle())
            provider.release.set()
            result = await meeting
            await asyncio.wait_for(idle, 1)
            self.assertEqual(result.status, "completed")



    async def test_closing_role_or_runtime_cancels_active_meeting(self):
        """关闭成员或整个运行时都会先收敛会议再释放资源。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("blacksmith", "elder"), "关闭成员", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            await h.pipeline.close_role("blacksmith", "test", drain=False)
            with self.assertRaises(asyncio.CancelledError):
                await meeting
            snapshot = h.pipeline.runtime.meeting_snapshot("meeting:1")
            self.assertEqual(snapshot.status, "canceled")
            self.assertIsNone(h.pipeline.runtime.get_role_runtime("blacksmith"))
            self.assertEqual(
                h.pipeline.runtime.get_role_runtime("elder").slot_state,
                SlotState.IDLE,
            )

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

        with tempfile.TemporaryDirectory() as directory:
            h = await self._build(directory, BlockingProvider())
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

    async def test_concurrent_finish_scope_records_one_terminal(self):
        """两个并发终态调用共享同一清理任务，只发布一次终态。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            finished = []
            h.events.on_event(MeetingFinished, finished.append)
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("blacksmith", "elder"), "并发收尾", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            scope = h.pipeline.runtime._sessions.get("meeting:1")
            self.assertIsNotNone(scope)
            snapshots = await asyncio.gather(
                h.pipeline.runtime._finish_scope(scope, "canceled", "first"),
                h.pipeline.runtime._finish_scope(scope, "canceled", "second"),
            )
            self.assertEqual([snapshot.status for snapshot in snapshots], ["canceled", "canceled"])
            self.assertEqual(len(finished), 1)
            await asyncio.gather(meeting, return_exceptions=True)
            await h.pipeline.wait_idle()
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
            with self.assertRaises(MeetingError) as duplicate:
                await h.pipeline.runtime.join_meeting("meeting:1", "aldric")
            self.assertEqual(duplicate.exception.reason, "already_member")
            with self.assertRaises(MeetingError) as unknown:
                await h.pipeline.runtime.join_meeting("meeting:1", "missing")
            self.assertEqual(unknown.exception.reason, "unknown_role")
            snapshot = h.pipeline.runtime.meeting_snapshot("meeting:1")
            self.assertEqual(snapshot.members, ("aldric", "eileen", "thomas"))
            self.assertIn(("thomas", "aldric"), snapshot.edges)
            self.assertIn(("eileen", "thomas"), snapshot.edges)
            self.assertEqual(len(joined), 1)
            thomas_texts = [
                entry.payload.get("text", "")
                for entry in h.pipeline.get_role_history("thomas")
                if entry.lane == "user"
            ]
            self.assertIn("会议开始：加入测试", thomas_texts)
            provider.release.set()
            result = await meeting
            self.assertEqual(
                [act.speaker_id for act in result.acts],
                ["aldric", "eileen", "thomas"],
            )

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

    async def test_leave_member_rules_and_reservation_release(self):
        """当前发言成员不能退出，其他成员退出后释放预约。"""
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

    async def test_role_effect_respects_current_act_boundaries(self):
        """当前 Act 的可见性与受众边界都拒绝越界角色效果。"""
        def visible_floor(view, candidates):
            """全员可听，但只有发言者可见。"""
            members = view.snapshot.members
            return MeetingTurn(candidates[0], members, (candidates[0],))

        def audience_floor(view, candidates):
            """只允许发言者自己接收本次 Act。"""
            return MeetingTurn(candidates[0], (candidates[0],), (candidates[0],))

        cases = (
            ("private", visible_floor, "not_visible"),
            ("closed", audience_floor, "outside_audience"),
        )
        for policy_name, floor, reason in cases:
            with self.subTest(policy=policy_name), tempfile.TemporaryDirectory() as directory:
                provider = BlockingProvider()
                h = await self._build(directory, provider)
                h.pipeline.runtime.register_meeting_policy(
                    policy_name, MeetingPolicy(floor=floor)
                )
                meeting = asyncio.create_task(
                    h.pipeline.submit(
                        MeetingRequest(
                            ("blacksmith", "elder"),
                            "角色效果边界",
                            "meeting:1",
                            policy=policy_name,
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
                self.assertEqual(receipt.reason, reason)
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


    async def test_rejected_say_still_projects_executed_action(self):
        """Say 被拒绝但动作执行时，成员只收到动作投影。"""
        class SpeechAndActionProvider:
            """同时返回台词与动作。"""

            async def complete(self, request: LLMRequest) -> LLMResponse:
                """生成固定台词与动作。"""
                return LLMResponse(
                    text=json.dumps(
                        {
                            "say": "这句不应被听见",
                            "actions": [{"type": "emote", "name": "alert"}],
                        },
                        ensure_ascii=False,
                    )
                )

        with tempfile.TemporaryDirectory() as directory:
            h = await self._build(directory, SpeechAndActionProvider())
            original = h.game.execute

            async def reject_say(role_id, action):
                """拒绝文本但允许动作。"""
                if isinstance(action, Say):
                    return ActionResult(False, "blocked")
                return await original(role_id, action)

            h.game.execute = reject_say
            await h.pipeline.submit(
                MeetingRequest(("blacksmith", "elder"), "部分输出", "meeting:1")
            )
            elder_texts = [
                entry.payload.get("text", "")
                for entry in h.pipeline.get_role_history("elder")
                if entry.kind == "action"
            ]
            self.assertTrue(any("alert" in text for text in elder_texts))
            self.assertFalse(any("这句不应被听见" in text for text in elder_texts))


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
                    "perceive",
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
                if entry.lane == "user"
            ]
            self.assertTrue(any("blocked" in text for text in elder_texts))

    async def test_each_step_is_a_meeting_act(self):
        """多 step 回合按 step 记录会议行为，工具轮台词也进入转录。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await self._build(directory, ToolRoundProvider())
            for role_id in ("blacksmith", "elder"):
                h.pipeline.update_role_card(
                    role_id,
                    {
                        "configs": {
                            "tool": {
                                "allowed": ["look"],
                                "max_rounds": 2,
                            }
                        }
                    },
                )
            result = await h.pipeline.submit(
                MeetingRequest(
                    ("blacksmith", "elder"), "多步发言", "meeting:1"
                )
            )
            self.assertEqual(result.status, "completed")
            self.assertEqual(
                [act.step_index for act in result.acts], [0, 1, 0, 1]
            )
            self.assertEqual(
                [act.kind for act in result.acts],
                ["speech", "speech", "speech", "speech"],
            )
            self.assertEqual(
                [act.say for act in result.acts],
                ["check1", "final2", "check3", "final4"],
            )
            self.assertEqual(
                len(
                    [
                        record
                        for record in h.pipeline.runtime.meeting_records(
                            "meeting:1"
                        )
                        if record.kind == "meeting_act"
                    ]
                ),
                4,
            )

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
        """会议事件完整，后续 act 依赖前一回合且原生调度规则已启用。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await self._build(directory)
            snapshot = h.pipeline.snapshot()
            self.assertEqual(
                snapshot["scheduler"]["base_rule"], "CompositeRule"
            )
            self.assertIn("committed", snapshot["scheduling"]["causal"])
            self.assertEqual(snapshot["scheduling"]["priority"]["kind"], "aging")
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
            h.pipeline.events.on_event(RolePatchCommitted, record_commit)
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

    async def test_meeting_records_replay_transcript_and_terminal(self):
        """会议记录流可重放转录与终态，不依赖内存缓存。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await self._build(directory)
            result = await h.pipeline.submit(
                MeetingRequest(("blacksmith", "elder"), "回放", "meeting:1")
            )
            self.assertEqual(result.status, "completed")
            records = h.pipeline.runtime.meeting_records("meeting:1")
            kinds = [record.kind for record in records]
            self.assertIn("meeting_opened", kinds)
            self.assertIn("meeting_finished", kinds)
            self.assertEqual(kinds.count("meeting_act"), len(result.acts))
            replay = h.pipeline.runtime.meeting_record_snapshot("meeting:1")
            self.assertIsNotNone(replay)
            self.assertEqual(replay.status, "completed")
            self.assertEqual(replay.members, result.members)
            self.assertEqual(
                [act.act_id for act in replay.acts],
                [act.act_id for act in result.acts],
            )
            self.assertEqual(
                [act.say for act in replay.acts],
                [act.say for act in result.acts],
            )

    async def test_unfinished_meeting_is_compensated_once(self):
        """只有 opened 没有 finished 的会议启动时补偿一次并落对账标记。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await self._build(directory)
            await h.pipeline.close()
            h.store.append(
                "meeting_opened",
                {
                    "meeting_id": "m-unfinished",
                    "topic": "中断的会议",
                    "members": ["blacksmith", "elder"],
                    "limits": {},
                    "priority": 0,
                },
            )
            pipeline = Pipeline(
                llm_provider=NumberedProvider(),
                context_builder=ContextBuilder(),
                record_store=h.store,
                game_input=h.game,
                game_output=h.game,
                runtime_cls=MeetingRuntime,
            )
            compensations = []
            pipeline.events.on_event(
                CompensationNeeded, compensations.append
            )
            await pipeline.open_role(make_card("blacksmith"))
            await asyncio.wait_for(pipeline.wait_idle(), timeout=2.0)
            self.assertEqual(
                [
                    (item.kind, item.payload.get("meeting_id"))
                    for item in compensations
                ],
                [("meeting_interrupted", "m-unfinished")],
            )
            self.assertEqual(
                [
                    record.data.get("meeting_id")
                    for record in h.store.read(kind="meeting_recovered")
                ],
                ["m-unfinished"],
            )
            await pipeline.close()

            again = Pipeline(
                llm_provider=NumberedProvider(),
                context_builder=ContextBuilder(),
                record_store=h.store,
                game_input=h.game,
                game_output=h.game,
                runtime_cls=MeetingRuntime,
            )
            repeated = []
            again.events.on_event(CompensationNeeded, repeated.append)
            await again.open_role(make_card("blacksmith"))
            await asyncio.wait_for(again.wait_idle(), timeout=2.0)
            self.assertEqual(repeated, [])
            self.assertEqual(
                len(h.store.read(kind="meeting_recovered")), 1
            )
            await again.close()

    async def test_meeting_turn_reports_interruption_once(self):
        """悬空会议回合只发回合级补偿，会议对账标记避免二次上报。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await self._build(directory)
            await h.pipeline.close()
            h.store.append(
                "meeting_opened",
                {
                    "meeting_id": "m-turn",
                    "topic": "回合中断",
                    "members": ["blacksmith"],
                    "limits": {},
                    "priority": 0,
                },
            )
            h.store.append(
                "turn_started",
                suspended_turn(
                    "blacksmith",
                    "blacksmith:meeting",
                    "meeting",
                    meta={"meeting_id": "m-turn"},
                ),
            )
            pipeline = Pipeline(
                llm_provider=NumberedProvider(),
                context_builder=ContextBuilder(),
                record_store=h.store,
                game_input=h.game,
                game_output=h.game,
                runtime_cls=MeetingRuntime,
            )
            compensations = []
            pipeline.events.on_event(
                CompensationNeeded, compensations.append
            )
            await pipeline.open_role(make_card("blacksmith"))
            await asyncio.wait_for(pipeline.wait_idle(), timeout=2.0)
            self.assertEqual(
                [item.kind for item in compensations],
                ["meeting_interrupted"],
            )
            self.assertEqual(
                [record.data.get("meeting_id")
                 for record in h.store.read(kind="meeting_recovered")],
                ["m-turn"],
            )
            await pipeline.close()

    async def test_meeting_edge_change_is_recorded_and_replayed(self):
        """外界剪边落记录，重放快照只排除该方向。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = BlockingProvider()
            h = await self._build(directory, provider)
            meeting = asyncio.create_task(
                h.pipeline.submit(
                    MeetingRequest(("blacksmith", "elder"), "剪边", "meeting:1")
                )
            )
            await asyncio.wait_for(provider.started.get(), 1)
            await h.pipeline.runtime.cut_meeting_edge(
                "meeting:1", "blacksmith", "elder", "test"
            )
            edge_records = [
                record
                for record in h.pipeline.runtime.meeting_records("meeting:1")
                if record.kind == "meeting_edge"
            ]
            self.assertEqual(len(edge_records), 1)
            self.assertTrue(edge_records[0].data["cut"])
            replay = h.pipeline.runtime.meeting_record_snapshot("meeting:1")
            self.assertNotIn(("blacksmith", "elder"), replay.edges)
            self.assertIn(("elder", "blacksmith"), replay.edges)
            provider.release.set()
            await meeting
