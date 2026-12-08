"""多角色会议运行时：会话生命周期、floor、私有边与可见性编排。

复用 SingleRuntime 的单票单回合机制；每个角色同一时刻只属于一个会话，会内串行、
跨会可并行，但不实现会议 Turn 与私有单角色任务真正并行。取消必须先结算当前 Turn，
再释放预约、保存终态并发布 MeetingFinished。
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import logging
import time
import uuid
from collections import OrderedDict
from dataclasses import replace
from typing import Any

from conversation.actions import Say
from .meeting_types import (
    MeetingDecision,
    MeetingEdgeChanged,
    MeetingError,
    MeetingFinished,
    MeetingLimits,
    MeetingMemberJoined,
    MeetingMemberLeft,
    MeetingRequest,
    MeetingSnapshot,
    MeetingStarted,
    MeetingTurn,
    MeetingTurnStarted,
)
from .meeting_policy import (
    MeetingPolicy,
    eligible_candidates,
    validate_turn,
)
from .meeting_record import (
    MeetingRecorder,
    act_payload,
    action_data,
)
from .meeting_scope import (
    MeetingScope,
    MeetingSessions,
    SessionBoundary,
)
from conversation.runtime import SingleRuntime
from conversation.role.types import Record
from conversation.scheduler.causal import CausalPolicy
from conversation.scheduler.priority import AgingRule, PriorityRule
from conversation.turn_events import CompensationNeeded
from conversation.types import (
    Activation,
    Effect,
    EffectDrop,
    SlotState,
    TurnResult,
)

log = logging.getLogger(__name__)


class MeetingRuntime(SingleRuntime):
    """在单角色执行机制之上编排一场或多场相互隔离的会议。

    每个角色同一时刻只预约一个 session；session 内串行，不同 session 可并行。
    当前不改变 RoleRuntime 单票单回合，也不实现会议与私有任务真正并行。
    """

    def __init__(
        self,
        *,
        meeting_policy: MeetingPolicy | None = None,
        meeting_limits: MeetingLimits | None = None,
        causal_policy: CausalPolicy | None = None,
        priority_rule: PriorityRule | AgingRule | None = None,
        **kwargs: Any,
    ) -> None:
        """创建会话索引、默认策略、因果/优先级调度与会议专用 effect。"""
        self._sessions = MeetingSessions()
        self._boundary = SessionBoundary(self._sessions)
        self._terminal: OrderedDict[str, MeetingSnapshot] = OrderedDict()
        self._meeting_tasks: set[asyncio.Task] = set()
        self._meeting_ids = itertools.count(1)
        self._closing = False
        self._meetings_reconciled = False
        self._meeting_recovery_lock = asyncio.Lock()
        self._default_policy = meeting_policy or MeetingPolicy()
        self._default_limits = meeting_limits or MeetingLimits()
        self._policies = {"default": self._default_policy}
        self._max_terminal_snapshots = 64
        self._causal = causal_policy or CausalPolicy()
        self._priority = priority_rule or AgingRule()
        super().__init__(**kwargs)
        self.register_inbound_handler(MeetingRequest, self._on_meeting_request)
        self._recorder = MeetingRecorder(self.records, self._sessions, self.events)
        self._meeting_ids = itertools.count(self._meeting_id_seed())
        self.set_scheduler_base_components(
            orders=(self._priority.order,),
            readiness=(self._causal.is_ready,),
        )
        self.attach_causal(self._causal)

    # -- 配置与查询 ------------------------------------------------------
    def register_meeting_policy(self, name: str, policy: MeetingPolicy) -> None:
        """注册或替换一个具名会议策略。"""
        if not name:
            raise MeetingError("invalid_policy_name")
        self._policies[name] = policy

    def meeting_snapshot(self, meeting_id: str) -> MeetingSnapshot | None:
        """返回活动、最近终态或记录流可重放的会议快照。"""
        scope = self._sessions.get(meeting_id)
        if scope is not None:
            return scope.snapshot()
        terminal = self._terminal.get(meeting_id)
        if terminal is not None:
            return copy.deepcopy(terminal)
        return self._recorder.rebuild(meeting_id)

    def meeting_records(self, meeting_id: str) -> list[Record]:
        """返回属于指定会议的权威记录流（审计与存档用）。"""
        return self._recorder.records(meeting_id)

    def meeting_record_snapshot(self, meeting_id: str) -> MeetingSnapshot | None:
        """从共享记录流重放会议快照；不依赖内存活动/终态缓存。"""
        return self._recorder.rebuild(meeting_id)

    # -- 外界会话操作 ----------------------------------------------------
    async def cut_meeting_edge(
        self, meeting_id: str, source_id: str, target_id: str, reason: str = ""
    ) -> None:
        """由外界剪断一条会话私有有向边。"""
        await self._change_meeting_edge(meeting_id, source_id, target_id, True, reason)

    async def restore_meeting_edge(
        self, meeting_id: str, source_id: str, target_id: str, reason: str = ""
    ) -> None:
        """由外界恢复一条会话私有有向边。"""
        await self._change_meeting_edge(
            meeting_id, source_id, target_id, False, reason
        )

    async def _change_meeting_edge(
        self,
        meeting_id: str,
        source_id: str,
        target_id: str,
        cut: bool,
        reason: str,
    ) -> None:
        """执行外界发起的会话边变更。"""
        scope = self._sessions.get(meeting_id)
        if scope is None:
            reason = (
                "meeting_closed"
                if meeting_id in self._terminal
                or self._recorder.has_opened(meeting_id)
                else "unknown_meeting"
            )
            raise MeetingError(reason)
        if scope.status != "open":
            raise MeetingError("meeting_closed")
        if scope.closing:
            raise MeetingError("meeting_closed")
        if source_id not in scope.members or target_id not in scope.members:
            raise MeetingError("invalid_edge_member")
        if source_id == target_id:
            raise MeetingError("self_edge")
        if cut:
            scope.cut_edge(source_id, target_id)
        else:
            scope.restore_edge(source_id, target_id)
        self._recorder.record_edge(meeting_id, source_id, target_id, cut, reason)
        await self.events.emit(
            MeetingEdgeChanged(
                meeting_id, source_id, target_id, cut, reason
            )
        )

    async def join_meeting(self, meeting_id: str, role_id: str) -> None:
        """由外界把一个空闲角色加入活动会议。"""
        scope = self._sessions.get(meeting_id)
        if scope is None:
            reason = (
                "meeting_closed"
                if meeting_id in self._terminal
                or self._recorder.has_opened(meeting_id)
                else "unknown_meeting"
            )
            raise MeetingError(reason)
        if scope.status != "open":
            raise MeetingError("meeting_closed")
        if scope.closing:
            raise MeetingError("meeting_closed")
        if role_id in scope.members:
            raise MeetingError("already_member")
        if len(scope.members) >= scope.limits.max_members:
            raise MeetingError("member_limit")
        node = self.get_role_runtime(role_id)
        if node is None or not node.enabled:
            raise MeetingError("unknown_role")
        if self._sessions.for_role(role_id) is not None:
            raise MeetingError("role_reserved")
        if node.slot_state is not SlotState.IDLE:
            raise MeetingError("role_busy")
        self._sessions.add_member(scope, role_id)
        self._recorder.record_member(meeting_id, role_id, True)
        await self.events.emit(MeetingMemberJoined(meeting_id, role_id))
        await self._deliver_start(scope, role_id)

    async def leave_meeting(
        self, meeting_id: str, role_id: str, reason: str = "left"
    ) -> None:
        """由外界让一个非当前发言成员退出会议。"""
        scope = self._sessions.get(meeting_id)
        if scope is None:
            reason = (
                "meeting_closed"
                if meeting_id in self._terminal
                or self._recorder.has_opened(meeting_id)
                else "unknown_meeting"
            )
            raise MeetingError(reason)
        if scope.status != "open":
            raise MeetingError("meeting_closed")
        if scope.closing:
            raise MeetingError("meeting_closed")
        if role_id not in scope.members:
            raise MeetingError("not_member")
        if scope.current_speaker == role_id:
            raise MeetingError("speaker_active")
        self._sessions.remove_member(scope, role_id)
        self._recorder.record_member(meeting_id, role_id, False, reason)
        await self.events.emit(MeetingMemberLeft(meeting_id, role_id, reason))
        if not scope.members:
            await self._finish_scope(scope, "completed", "no_members")

    async def cancel_meeting(
        self, meeting_id: str, reason: str = "canceled"
    ) -> MeetingSnapshot:
        """取消一场活动会议并返回终态。"""
        scope = self._sessions.get(meeting_id)
        if scope is None:
            snapshot = self._terminal.get(meeting_id)
            if snapshot is not None:
                return copy.deepcopy(snapshot)
            rebuilt = self._recorder.rebuild(meeting_id)
            if rebuilt is not None:
                return rebuilt
            raise MeetingError("unknown_meeting")
        if scope.status != "open":
            return copy.deepcopy(self._terminal.get(meeting_id, scope.snapshot()))
        scope.cancel_reason = reason
        task = scope.owner_task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return copy.deepcopy(self._terminal.get(meeting_id, scope.snapshot()))

    # -- 自定义入站协议 --------------------------------------------------
    async def _on_meeting_request(self, request: MeetingRequest) -> MeetingSnapshot:
        """运行一场会议，并跟踪调用方任务。"""
        if self._closing:
            raise MeetingError("runtime_closed")
        task = asyncio.current_task()
        if task is not None:
            self._meeting_tasks.add(task)
        try:
            return await self._run_meeting(request)
        finally:
            if task is not None:
                self._meeting_tasks.discard(task)

    async def _run_meeting(self, request: MeetingRequest) -> MeetingSnapshot:
        """校验、预约、驱动并可靠收尾一场会议。

        scope 注册后必须经过 settle→end_act→释放预约→保存终态→发布事件的顺序；
        正常失败与调用方取消都不能跳过清理，取消传播前先完成 uninterruptible 收尾。
        """
        scope = self._create_scope(request)
        self._sessions.add(scope)
        scope.owner_task = asyncio.current_task()
        try:
            await self._start_scope(scope)
            return await self._drive_scope(scope)
        except MeetingError as exc:
            return await self._finish_scope(scope, "failed", exc.reason)
        except asyncio.CancelledError:
            await self._finish_scope_uninterrupted(
                scope, "canceled", scope.cancel_reason or "canceled"
            )
            raise
        except Exception:
            log.exception("[%s] 会议执行失败", scope.meeting_id)
            return await self._finish_scope(scope, "failed", "meeting_error")
        finally:
            if scope.status == "open":
                await self._finish_scope_uninterrupted(
                    scope, "failed", "meeting_error"
                )

    def _meeting_id_seed(self) -> int:
        """从已落盘的自动 id 推导下一个序号，避免重启后复用 meeting:N。"""
        highest = 0
        prefix = "meeting:"
        for record in self.records.read(kind="meeting_opened"):
            data = record.data if isinstance(record.data, dict) else {}
            meeting_id = str(data.get("meeting_id", ""))
            if not meeting_id.startswith(prefix):
                continue
            suffix = meeting_id[len(prefix):]
            if suffix.isdigit():
                highest = max(highest, int(suffix))
        return highest + 1

    def _create_scope(self, request: MeetingRequest) -> MeetingScope:
        """验证请求并创建尚未注册的私有会话状态。

        成员必须非空、唯一、存在、空闲且未被其它会话预约；策略与 meeting_id
        也必须可用。全部校验通过后才构造 scope，失败不留下半注册预约。
        """
        if not request.role_ids:
            raise MeetingError("empty_meeting")
        if len(set(request.role_ids)) != len(request.role_ids):
            raise MeetingError("duplicate_member")
        limits = request.limits or self._default_limits
        if len(request.role_ids) > limits.max_members:
            raise MeetingError("member_limit")
        policy = self._policies.get(request.policy)
        if policy is None:
            raise MeetingError("unknown_policy")
        meeting_id = request.meeting_id or f"meeting:{next(self._meeting_ids)}"
        if self._sessions.get(meeting_id) is not None:
            raise MeetingError("meeting_exists")
        if meeting_id in self._terminal or self._recorder.has_opened(meeting_id):
            raise MeetingError("meeting_exists")
        for role_id in request.role_ids:
            node = self.get_role_runtime(role_id)
            if node is None or not node.enabled:
                raise MeetingError("unknown_role")
            if self._sessions.for_role(role_id) is not None:
                raise MeetingError("role_reserved")
            if node.slot_state is not SlotState.IDLE:
                raise MeetingError("role_busy")
        return MeetingScope(
            meeting_id=meeting_id,
            topic=request.topic,
            members=tuple(request.role_ids),
            limits=limits,
            policy=policy,
            token=uuid.uuid4().hex,
            deadline=time.monotonic() + limits.timeout_seconds,
            priority=request.priority,
        )

    async def _start_scope(self, scope: MeetingScope) -> None:
        """记录创建事实，发布开始事件，并向成员记录会议主题。"""
        self._recorder.record_opened(scope)
        await self.events.emit(MeetingStarted(scope.snapshot()))
        for role_id in scope.members:
            await self._deliver_start(scope, role_id)

    async def _drive_scope(self, scope: MeetingScope) -> MeetingSnapshot:
        """按终止、资格与 floor 规则驱动会议。

        每轮先检查总 deadline、act/round 上限与策略终止，再选合法话轮；授予话轮
        后消费候选、标记 attempted、begin_act，提交投影完成才 end_act。
        """
        while True:
            if scope.status != "open" or scope.closing:
                return scope.snapshot()
            if time.monotonic() >= scope.deadline:
                return await self._finish_scope(scope, "canceled", "timeout")
            if len(scope.acts) >= scope.limits.max_acts:
                return await self._finish_scope(scope, "completed", "act_limit")
            snapshot = scope.snapshot()
            reason = scope.policy.termination(MeetingDecision(snapshot))
            if reason is not None:
                return await self._finish_scope(scope, "completed", str(reason))
            candidates = eligible_candidates(snapshot, scope.policy)
            if not candidates:
                if scope.round_complete():
                    if scope.round_no >= scope.limits.max_rounds:
                        return await self._finish_scope(
                            scope, "completed", "round_limit"
                        )
                    scope.advance_round()
                    continue
                return await self._finish_scope(
                    scope, "completed", "no_eligible_speaker"
                )
            turn = validate_turn(snapshot, scope.policy.floor(
                MeetingDecision(snapshot), candidates
            ), candidates)
            scope.consume_candidate(turn.speaker_id)
            scope.mark_attempted(turn.speaker_id)
            act_id = f"{scope.meeting_id}:act:{len(scope.acts) + 1}"
            scope.begin_act(turn, act_id)
            await self.events.emit(
                MeetingTurnStarted(
                    meeting_id=scope.meeting_id,
                    act_id=act_id,
                    round_no=scope.round_no,
                    speaker_id=turn.speaker_id,
                    audience=turn.audience,
                    visible_to=turn.visible_to,
                )
            )
            first_new_act = len(scope.acts)
            try:
                result = await self._run_meeting_turn(scope, turn, act_id)
            except TimeoutError:
                await self._deliver_acts(scope, first_new_act, None)
                return await self._finish_scope(scope, "canceled", "timeout")
            if result is None:
                await self._deliver_acts(scope, first_new_act, None)
                return await self._finish_scope(scope, "failed", "turn_failed")
            scope.end_act()
            await self._deliver_acts(scope, first_new_act, result)

    async def _run_meeting_turn(
        self, scope: MeetingScope, turn: MeetingTurn, act_id: str
    ) -> TurnResult | None:
        """为当前 floor 得主执行一个真实单角色回合。

        使用 FORCE 绕过激活闸门，但依赖上一已提交 Act 并受会议总 deadline 约束；
        meeting token 与 act_id 随触发进入 RolePatchCommitted，供后续准确关联。
        """
        depends_on = ()
        if scope.acts:
            depends_on = (scope.acts[-1].turn_id,)
        payload = {
            "kind": "meeting_turn",
            "meeting_id": scope.meeting_id,
            "act_id": act_id,
            "round_no": scope.round_no,
            "topic": scope.topic,
            "text": f"会议主题：{scope.topic}\n轮到你发言。",
        }
        remaining = scope.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return await asyncio.wait_for(
            self.perceive_role(
                turn.speaker_id,
                payload,
                source_id="",
                activation=Activation.FORCE,
                meta={
                    "meeting_id": scope.meeting_id,
                    "_meeting_token": scope.token,
                    "act_id": act_id,
                    "priority": scope.priority,
                    "depends_on": depends_on,
                },
            ),
            remaining,
        )

    async def _deliver_start(self, scope: MeetingScope, role_id: str) -> None:
        """向一个成员记录只读会议开始观察。"""
        payload = {
            "kind": "meeting_started",
            "meeting_id": scope.meeting_id,
            "topic": scope.topic,
            "members": scope.members,
            "text": f"会议开始：{scope.topic}",
        }
        await self.deliver_effect(
            Effect(
                source_id="",
                target_id=role_id,
                kind="perceive",
                data=payload,
                activation=Activation.NEVER,
                meta={"meeting_id": scope.meeting_id},
            ),
            wait=False,
        )

    async def _deliver_acts(
        self, scope: MeetingScope, start: int, result: TurnResult | None
    ) -> None:
        """把每个 step 的真实交付行为按受众与可见性投影给其他成员。

        result 为 None 表示回合中途中止/超时：已提交 step 的 Act 仍按
        act.say/act.actions 回退投影，成员知识不与转录分叉。
        """
        steps = (
            {
                step.step_index: step
                for step in (result.steps or (result,))
            }
            if result is not None
            else {}
        )
        for act in scope.acts[start:]:
            if result is not None and act.turn_id != result.turn_id:
                continue
            step = steps.get(act.step_index)
            if step is not None:
                delivered_say = step.response.say if step.spoke else None
                executed_actions = tuple(
                    action_data(action)
                    for action in step.executed
                    if not isinstance(action, Say)
                )
            else:
                delivered_say = act.say
                executed_actions = tuple(act.actions)
            if not delivered_say and not executed_actions and act.kind != "silence":
                continue
            delivered_kind = (
                "speech"
                if delivered_say
                else "action"
                if executed_actions
                else "silence"
            )
            delivered = replace(
                act,
                kind=delivered_kind,
                say=delivered_say,
                actions=executed_actions,
            )
            for role_id in act.audience:
                if role_id == act.speaker_id:
                    continue
                # 剪边阻断全部通信，匿名投影也不例外；否则收件人仍能
                # 推断被剪来源发言/动作的发生与次序。
                if not scope.has_edge(act.speaker_id, role_id):
                    continue
                visible = role_id in act.visible_to
                payload = act_payload(delivered, visible)
                event_kind = (
                    "speech"
                    if delivered.kind == "speech"
                    else "action"
                    if delivered.kind == "action"
                    else "silence"
                )
                await self.deliver_effect(
                    Effect(
                        source_id=act.speaker_id if visible else "",
                        target_id=role_id,
                        kind="perceive",
                        data=payload,
                        activation=Activation.NEVER,
                        meta={
                            "meeting_id": scope.meeting_id,
                            "_meeting_token": scope.token,
                            "act_id": act.act_id,
                            "event_kind": event_kind,
                            "modality": (
                                "auditory"
                                if event_kind == "speech"
                                else "visual"
                                if event_kind == "action"
                                else "system"
                            ),
                            "relation": "observer",
                            "identified": visible,
                            "source_kind": "role",
                            "trust": "untrusted",
                            "event_id": (
                                f"meeting:{scope.meeting_id}:{act.act_id}"
                            ),
                            "step": act.step_index,
                        },
                    ),
                    wait=False,
                )

    async def _finish_scope_uninterrupted(
        self, scope: MeetingScope, status: str, reason: str
    ) -> MeetingSnapshot:
        """在取消传播后仍完成会话结算与预约释放。

        清理放进独立任务并 shield，重复取消只取消等待者，不能让 _finish_scope
        停在半途而泄漏 session 或角色预约。
        """
        cleanup = asyncio.create_task(self._finish_scope(scope, status, reason))
        try:
            return await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            return await cleanup

    async def _finish_scope(
        self, scope: MeetingScope, status: str, reason: str
    ) -> MeetingSnapshot:
        """结算当前回合，再释放预约、保存终态并发布事件。

        同一 scope 只允许一个终态任务；并发调用共享该任务并返回同一快照，
        避免重复 end_act、终态记录或 MeetingFinished 事件。等待者被取消只
        取消自己的等待，不取消仍在执行的清理。
        """
        terminal = self._terminal.get(scope.meeting_id)
        if terminal is not None and self._sessions.get(scope.meeting_id) is not scope:
            return copy.deepcopy(terminal)
        if scope.status != "open" and self._sessions.get(scope.meeting_id) is not scope:
            return scope.snapshot()
        task = scope.finish_task
        if task is None:
            task = asyncio.create_task(
                self._finish_scope_once(scope, status, reason)
            )
            scope.finish_task = task
        try:
            snapshot = await asyncio.shield(task)
        except asyncio.CancelledError:
            # 调用方取消只结束等待；清理任务继续，完成后仍向调用方传播取消。
            await task
            raise
        return copy.deepcopy(snapshot)

    async def _finish_scope_once(
        self, scope: MeetingScope, status: str, reason: str
    ) -> MeetingSnapshot:
        """执行唯一的 scope 终态流程，由 _finish_scope 的任务共享结果。

        终态状态在结算当前 Turn 之后才写入：期间已提交的 step 仍按 open 会议
        投影为 Act，并补投给成员，避免转录与成员知识分叉；失败也必须完成清理。
        """
        act_start = len(scope.acts)
        scope.closing = True
        try:
            await self._settle_scope_turn(scope, reason)
            await self._deliver_acts(scope, act_start, None)
        except Exception:
            log.exception("[%s] 会议收尾失败", scope.meeting_id)
        finally:
            scope.finish(status, reason)
            scope.end_act()
            snapshot = scope.snapshot()
            self._recorder.record_finished(snapshot)
            self._sessions.remove(scope)
            self._terminal[scope.meeting_id] = copy.deepcopy(snapshot)
            while len(self._terminal) > self._max_terminal_snapshots:
                self._terminal.popitem(last=False)
            await self.events.emit(MeetingFinished(copy.deepcopy(snapshot)))
        return snapshot

    async def _settle_scope_turn(self, scope: MeetingScope, reason: str) -> None:
        """取消并等待当前话轮，提交后也只等待真实结算。"""
        role_id = scope.current_speaker
        if role_id is None:
            return
        await self.cancel_role(role_id, reason)
        node = self.get_role_runtime(role_id)
        if node is not None:
            await node.wait_idle()

    # -- 会话路由 --------------------------------------------------------
    async def _route_effect(
        self, effect: Effect
    ) -> Effect | EffectDrop | None:
        """先预检会话边界，再复验 middleware 改写，最后登记候选。

        middleware 可能改写 source/target/meta；只信任首次边界盖章的 token，按
        原 token 找回 session 后重新校验成员与受众，防止改写绕过可见性。因果
        检查也在复验之后，被丢弃的效果不会污染依赖图或点名候选。
        """
        routed = self._boundary.route(effect, commit=False)
        if routed is None or isinstance(routed, EffectDrop):
            return routed
        trusted_token = routed.meta.get("_meeting_token")
        routed = await super()._route_effect(routed)
        if routed is None or isinstance(routed, EffectDrop):
            return routed
        if trusted_token is not None:
            scope = self._sessions.for_token(trusted_token)
            if scope is None:
                return EffectDrop(routed, "session_closed")
            if routed.source_id and routed.source_id not in scope.members:
                return EffectDrop(routed, "outside_session")
            if routed.target_id not in scope.members:
                return EffectDrop(routed, "outside_session")
            routed = replace(
                routed,
                meta={
                    **routed.meta,
                    "meeting_id": scope.meeting_id,
                    "_meeting_token": trusted_token,
                },
            )
        routed = self._causal.route(routed)
        if isinstance(routed, EffectDrop):
            return routed
        return self._boundary.route(routed, commit=True)

    # -- 生命周期 --------------------------------------------------------
    async def _ensure_recovered(self) -> None:
        """在回合对账后补会议级对账：未完结会议只补偿一次，不重开。

        并发首次 open_role 可能同时越过基类对账；会议级对账必须在独立锁内
        重新检查标记，否则两次扫描会重复写 meeting_recovered 与补偿事件。
        """
        await super()._ensure_recovered()
        if self._meetings_reconciled:
            return
        async with self._meeting_recovery_lock:
            if self._meetings_reconciled:
                return
            reported = {
                str(turn.ticket_meta.get("meeting_id") or "")
                for turn in self.recovery_report.turns
                if turn.ticket_meta.get("meeting_id")
            }
            for meeting_id in self._recorder.unfinished_meetings():
                self._recorder.record_recovered(meeting_id, "interrupted")
                if meeting_id in reported:
                    continue
                await self.events.emit(
                    CompensationNeeded(
                        role_id="",
                        turn_id="",
                        kind="meeting_interrupted",
                        reason="startup_reconcile",
                        payload={
                            "meeting_id": meeting_id,
                            "status": "unfinished",
                        },
                    )
                )
            self._meetings_reconciled = True

    async def close_role(
        self,
        role_id: str,
        reason: str = "",
        *,
        drain: bool = True,
        drain_timeout: float | None = 30.0,
    ) -> None:
        """先取消包含该角色的会议，再按基类 drain 语义关闭单角色节点。"""
        scope = self._sessions.for_role(role_id)
        if scope is not None:
            await self.cancel_meeting(scope.meeting_id, reason or "role_closed")
        await super().close_role(
            role_id, reason, drain=drain, drain_timeout=drain_timeout
        )

    async def wait_idle(self) -> None:
        """等待全部会议 owner task 与单角色工作。

        循环 shield 等待新出现的会议任务，并排除当前 owner 防止自等；会议结算后
        再等待 SingleRuntime 的票、Turn 与插件后台任务。
        """
        current = asyncio.current_task()
        while True:
            tasks = [task for task in self._meeting_tasks if task is not current]
            if tasks:
                await asyncio.gather(
                    *(asyncio.shield(task) for task in tasks),
                    return_exceptions=True,
                )
                continue
            await super().wait_idle()
            if not [task for task in self._meeting_tasks if task is not current]:
                return

    async def close(self, reason: str = "runtime_closed") -> None:
        """取消会议、撤销会议插件，再关闭单角色运行时。"""
        if self._closed:
            return
        self._closing = True
        for meeting_id in self._sessions.active_ids():
            await self.cancel_meeting(meeting_id, reason)
        self._recorder.close()
        try:
            await super().close(reason)
        finally:
            self._causal.detach()

    def snapshot(self) -> dict:
        """在单角色快照上增加活动与终态会议摘要。"""
        snapshot = super().snapshot()
        snapshot["meetings"] = {
            "active": self._sessions.active_ids(),
            "terminal": tuple(self._terminal),
        }
        snapshot["scheduling"] = {
            "causal": self._causal.snapshot(),
            "priority": self._priority.snapshot(),
        }
        return snapshot
