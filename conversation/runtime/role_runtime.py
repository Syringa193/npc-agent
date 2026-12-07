"""角色的准入账本：观察记录、pending、取餐票与叫号后的 Turn。

每个角色只有一个准入账本和至多一个活跃 Turn。所有改变节点的请求都以
Effect 到达 `receive_effect`，由注册的 handler 执行；每节点接收入口串行
（asyncio.Lock），保证并发效果 last-wins 且账本不被破坏。

三条硬规则：
- 先记录后排队：perceive handler 先写观察入历史，再评估激活；
- pending 只属于准入账本：忙时 defer 不再由插件私藏，settle 后统一结算；
- 叫号后执行状态归 Turn；未 settle 前不得发放下一张票。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from typing import TYPE_CHECKING

from conversation.effects import EffectRegistry
from conversation.scheduler import QueueFullError
from conversation.role.types import (
    HistoryEntry,
    HistoryObservation,
    RoleCard,
    RolePatch,
    TurnPhase,
    TurnToken,
)
from conversation.turn_events import (
    ActivationDeferred,
    ActivationDropped,
    ActivationMerged,
    CancelTooLate,
    EffectApplied,
    EffectRejected,
    HistoryCommitted,
    ObservationRecorded,
    TicketCanceled,
    TurnAdmitted,
)
from conversation.types import (
    Activation,
    ActivationContext,
    ActivationDecision,
    ActivationStrength,
    AdmissionTicket,
    Effect,
    EffectReceipt,
    EffectResult,
    EventStream,
    PendingActivation,
    SlotState,
    TurnAbortOutcome,
    TurnResult,
    max_strength,
)

from .turn import Turn

if TYPE_CHECKING:
    from conversation.activation.binding import RoleActivation
    from conversation.plugins.precommit import PrecommitChain
    from conversation.role.manager import RoleManager
    from conversation.role.types import RoleView
    from conversation.runtime import SingleRuntime
    from conversation.scheduler import Scheduler

log = logging.getLogger(__name__)


class RoleRuntime:
    """单角色准入账本：pending、取餐票、活跃 Turn 与 effect 唯一入口。

    至多一张在途票和一个活跃 Turn；pending 是唯一软触发且不占调度。观察先入
    历史，generation 淘汰旧工作，Turn settle 后才放行下一张票。
    """

    def __init__(
        self,
        role_id: str,
        *,
        roles: "RoleManager",
        runtime: "SingleRuntime",
        events: EventStream,
        activation: "RoleActivation",
        scheduler: "Scheduler",
        precommit_policy: "PrecommitChain",
        effect_registry: EffectRegistry,
        enabled: bool = True,
    ) -> None:
        """建立节点账本并保存激活入口与事件依赖。"""
        self.id = role_id
        self.enabled = enabled
        self.generation = 0
        self._roles = roles
        self._runtime = runtime
        self._scheduler = scheduler
        self._events = events
        self._activation = activation
        self._precommit_policy = precommit_policy
        self._effects = effect_registry
        self._lock = asyncio.Lock()
        self._pending: PendingActivation | None = None
        self._ticket: AdmissionTicket | None = None
        self._cancelled_tickets: dict[str, str] = {}
        self._active_turn: Turn | None = None
        self._last_turn: Turn | None = None
        self._ticket_tasks: set[asyncio.Task] = set()
        self._knowledge_upto = 0

    # -- 依赖 ------------------------------------------------------------
    @property
    def runtime(self) -> "SingleRuntime":
        """所属对话层 runtime 门面。"""
        return self._runtime

    @property
    def events(self) -> EventStream:
        """事件流。"""
        return self._events

    @property
    def roles(self) -> "RoleManager":
        """角色域门面；节点只通过它读取或修改角色。"""
        return self._roles

    @property
    def role_view(self) -> "RoleView | None":
        """目标角色的只读视图；不存在时返回 None。"""
        return self._roles.view(self.id)

    # -- 账本投影 --------------------------------------------------------
    @property
    def busy(self) -> bool:
        """是否有取餐票或活跃 Turn；pending 单独存在不算占用调度。"""
        return self._ticket is not None or self._active_turn is not None

    @property
    def slot_state(self) -> SlotState:
        """账本只读投影。"""
        if self._active_turn is not None:
            return SlotState.RUNNING
        if self._ticket is not None:
            return SlotState.QUEUED
        if self._pending is not None:
            return SlotState.PENDING
        return SlotState.IDLE

    @property
    def phase(self) -> TurnPhase:
        """活跃回合的观测相位；无回合时为 IDLE。"""
        if self._active_turn is None:
            return TurnPhase.IDLE
        return self._active_turn.phase

    @property
    def current_token(self) -> TurnToken | None:
        """活跃回合令牌；仅排队票时返回 None。"""
        if self._active_turn is None:
            return None
        return self._active_turn.current_token

    @property
    def current_ticket(self) -> AdmissionTicket | None:
        """当前活跃 Turn 或排队票；空闲/暂缓时为 None。"""
        if self._active_turn is not None:
            return self._active_turn.ticket
        return self._ticket

    @property
    def active_turn(self) -> Turn | None:
        """当前活跃 Turn；供 runtime 关闭时判断提交后补偿。"""
        return self._active_turn

    @property
    def last_turn(self) -> Turn | None:
        """最近一次叫号创建的 Turn，供关闭流程判断取消期间是否提交。"""
        return self._last_turn

    @property
    def pending(self) -> PendingActivation | None:
        """当前暂缓的激活意图；同一角色至多一个。"""
        return self._pending

    def bump_generation(self) -> int:
        """递增并返回本节点的准入代号。"""
        self.generation += 1
        return self.generation

    # -- 可继承的骨架 ----------------------------------------------------
    async def _apply_effect(self, effect: Effect) -> EffectResult | None:
        """异步分发 effect 到 handler；扩展可覆盖注册表或增加分支。"""
        return await self._effects.apply(self, effect)

    def _trigger_for(self, effect: Effect) -> dict:
        """返回效果携带的开放触发载荷。"""
        return effect.data

    async def _decide_activation(
        self, effect: Effect, *, recheck: bool = False
    ) -> ActivationDecision:
        """把触发上下文交给角色激活入口，由 activation 完成裁决。"""
        context = self._activation_context(effect)
        if recheck:
            context = ActivationContext(
                role_id=context.role_id,
                turn_id=context.turn_id,
                trigger=context.trigger,
                role=context.role,
                current_ticket=context.current_ticket,
                recheck=True,
            )
        return await self._activation.decide(context)

    async def _after_commit(self, event: HistoryCommitted) -> None:
        """提交后的扩展钩子；默认不做任何事。"""
        return None

    # -- effect 唯一入口 -------------------------------------------------
    async def post_effect(self, effect: Effect) -> EffectReceipt | None:
        """把回合内 effect 交给投递层；成功不回执，失败才返回原因。

        源节点不等待目标回合；投递是否触发目标开工由目标自己决定。成功返回
        None，失败返回未受理回执，调用方只把它当作投递失败通知。
        """
        receipt = await self._runtime.deliver_effect(effect, wait=False)
        return None if receipt.accepted else receipt

    async def receive_effect(
        self, effect: Effect, *, wait: bool = True
    ) -> EffectReceipt:
        """接收一条效果；每节点串行处理，激活后可等待回合结果。"""
        # 锁外快速拒绝已关闭节点；锁内还会再查一次以关闭并发竞态。
        if not self.enabled and not (
            effect.kind == "cancel"
            and effect.meta.get("runtime_internal") is True
        ):
            return EffectReceipt(False, "target_disabled")
        current = self.current_ticket
        turn_id = current.token.turn_id if current is not None else ""
        if effect.source_id and effect.source_id == effect.target_id:
            return await self._reject_effect(effect, turn_id, "self_target")
        async with self._lock:
            if not self.enabled and not (
                effect.kind == "cancel"
                and effect.meta.get("runtime_internal") is True
            ):
                return EffectReceipt(False, "target_disabled")
            if not self._roles.has(self.id):
                return EffectReceipt(False, "missing_role")
            before_view = self._roles.view(self.id)
            before_seq = before_view.last_seq if before_view is not None else 0
            try:
                result = await self._apply_effect(effect)
            except Exception:
                log.exception("[%s] effect handler 失败: %s", self.id, effect.kind)
                return await self._reject_effect(effect, turn_id, "handler_error")
            if result is None:
                return await self._reject_effect(effect, turn_id, "unknown_kind")
            after_view = self._roles.view(self.id)
            after_seq = after_view.last_seq if after_view is not None else 0
            observation_seq = after_seq if after_seq > before_seq else 0
            await self._events.emit(
                EffectApplied(
                    effect,
                    request_work=result.request_work,
                    detail=result.detail,
                )
            )
            if effect.kind == "perceive":
                await self._events.emit(
                    ObservationRecorded(
                        self.id,
                        str(effect.data.get("kind", "perceived")),
                        effect.source_id,
                        seq=observation_seq,
                    )
                )
            if not result.request_work:
                return EffectReceipt(True, result.reason)
            future, reason = await self._request_activation(
                effect, observation_seq
            )
        if future is None or not wait:
            return EffectReceipt(True, reason)
        return EffectReceipt(True, reason, await future)

    async def _reject_effect(
        self, effect: Effect, turn_id: str, reason: str
    ) -> EffectReceipt:
        """广播 effect 拒绝事实并返回未受理回执。"""
        await self._events.emit(
            EffectRejected(effect=effect, turn_id=turn_id, reason=reason)
        )
        return EffectReceipt(False, reason)

    def record_observation(
        self, observation: HistoryObservation | HistoryEntry
    ) -> None:
        """把感知渲染成角色视角条目并写入历史；perceive handler 的写入口。"""
        if self._roles.has(self.id):
            self._roles.record_observation(self.id, observation)

    def update_card(self, updates: dict) -> tuple[str, ...] | None:
        """把 effect/管理性卡映射立即交给角色域字段级写入口。

        卡/配置与观察一样实时生效：活跃 Turn 的下一次模型请求会读到新卡。
        关闭中的节点拒绝更新；空映射不写入。
        """
        if not self.enabled or not self._roles.has(self.id):
            return None
        allowed = RoleCard.CONTENT_FIELDS + ("configs",)
        accepted = tuple(key for key in updates if key in allowed)
        patch = RolePatch.from_card_mapping(updates)
        if not patch.updates:
            return ()
        self._roles.apply(self.id, patch)
        return accepted

    def _write_terminal_snapshot(
        self, turn_id: str, kind: str, seq: int
    ) -> None:
        """写一条终态检查点；快照只存派生状态，记录流仍是权威。

        快照携带当前未结算 pending：终态记录先于 settle 释放写入，
        全量兜底重放的水位窗口才不会把必跑意图排除在外。
        """
        pending = self._pending
        self.runtime._append_record(
            "turn_ledger_snapshot",
            {
                "role_id": self.id,
                "watermark_seq": seq,
                "last_terminal": {
                    "turn_id": turn_id,
                    "kind": kind,
                    "seq": seq,
                },
                "pending": (
                    {
                        "trigger": pending.trigger,
                        "observation_seq": pending.observation_seq,
                        "required": pending.required,
                        "strength": pending.strength.value,
                        "reason": pending.reason,
                        "meta": dict(pending.meta),
                    }
                    if pending is not None
                    else None
                ),
            },
        )

    def restore_pending(
        self,
        trigger: Effect,
        observation_seq: int,
        *,
        required: bool,
        strength: ActivationStrength,
        reason: str = "startup_reconcile",
    ) -> None:
        """启动对账把被悬空回合抑制的必跑 pending 重新登记进节点。

        在重开票之后调用：activation_pending 记录落在 turn_ticket 之后，
        持久折叠不会把 pending 清掉；重开回合 settle 时按正常路径放行。
        调用方回执跨崩溃不保留，工作本身必须继续。
        """
        if not self.enabled or self._pending is not None:
            return
        self._pending = PendingActivation(
            trigger=trigger,
            meta=dict(trigger.meta),
            observation_seq=observation_seq,
            required=required,
            reason=reason,
            triggers=(trigger,),
            futures=[],
            strength=strength,
        )
        self._record_pending(self._pending)

    # -- 激活裁决与暂缓 --------------------------------------------------
    async def _request_activation(
        self, effect: Effect, observation_seq: int
    ) -> tuple[asyncio.Future | None, str]:
        """闸门 → 准入裁决 → 发票或合并 pending；返回结果 future 与原因。

        空闲时投递即完整裁决（全局闸门 + 角色策略）；忙时只跑全局硬闸门，
        角色策略留到 settle 用最新视图判定。强度决定 pending 形态与是否
        在提交点前中止当前 Turn。
        """
        if not self._roles.has(self.id):
            return None, "missing_role"
        if effect.activation is Activation.NEVER:
            return None, "record_only"
        busy = self.busy
        if effect.activation is Activation.FORCE:
            decision = ActivationDecision(
                True, strength=effect.strength, reason="forced"
            )
        elif busy:
            gate = await self._activation.gate(self._activation_context(effect))
            if not gate.activate:
                self._record_admission(
                    False, effect, observation_seq, effect.strength, gate.reason
                )
                await self._events.emit(
                    TurnAdmitted(
                        self.id, effect, False, gate.reason or "gate_rejected"
                    )
                )
                return None, gate.reason or "gate_rejected"
            decision = ActivationDecision(
                True,
                strength=effect.strength,
                reason=gate.reason or "gate_passed",
            )
        else:
            decision = await self._decide_activation(effect)
            if decision.activate:
                decision = ActivationDecision(
                    True,
                    strength=max_strength(decision.strength, effect.strength),
                    reason=decision.reason,
                )
        required = (
            effect.activation is Activation.FORCE or decision.strength.required
        )
        self._record_admission(
            decision.activate,
            effect,
            observation_seq,
            decision.strength,
            decision.reason,
        )
        if not decision.activate:
            await self._events.emit(
                TurnAdmitted(
                    self.id,
                    effect,
                    False,
                    decision.reason or "gate_rejected",
                )
            )
            return None, decision.reason or "gate_rejected"
        future = asyncio.get_running_loop().create_future()
        if busy:
            await self._defer(
                effect,
                observation_seq,
                required=required,
                strength=decision.strength,
                reason=decision.reason or "deferred",
                futures=[future],
                merge=True,
            )
            await self._events.emit(
                TurnAdmitted(self.id, effect, True, decision.reason or "deferred")
            )
            if required and self._active_turn is None:
                self.bump_generation()
                self._mark_ticket_cancelled("superseded")
                await self._cancel_queued("superseded")
            elif decision.strength is ActivationStrength.INTERRUPT:
                turn = self._active_turn
                if turn is not None:
                    turn.cancel("interrupted")
            return future, (
                "interrupted"
                if decision.strength is ActivationStrength.INTERRUPT
                else ("queued" if required else "deferred")
            )
        await self._clear_pending("superseded")
        await self._events.emit(
            TurnAdmitted(
                self.id,
                effect,
                True,
                decision.reason or "activated",
            )
        )
        self._admit(
            effect,
            observation_seq,
            [future],
            strength=decision.strength,
        )
        return future, "activated"

    def _activation_context(self, effect: Effect) -> ActivationContext:
        """构造激活策略看到的上下文快照。"""
        current = self.current_ticket
        return ActivationContext(
            role_id=self.id,
            turn_id=current.token.turn_id if current is not None else "",
            trigger=effect,
            role=self._roles.view(self.id),
            current_ticket=current,
        )

    def _record_admission(
        self,
        admitted: bool,
        effect: Effect,
        observation_seq: int,
        strength: ActivationStrength,
        reason: str,
    ) -> None:
        """把一次准入裁决写成可恢复的记录事实。"""
        self.runtime._append_record(
            "turn_admitted",
            {
                "role_id": self.id,
                "admitted": admitted,
                "strength": strength.value,
                "required": (
                    effect.activation is Activation.FORCE or strength.required
                ),
                "reason": reason or effect.reason,
                "trigger": effect,
                "observation_seq": observation_seq,
                "enqueued_at": time.monotonic(),
                "generation": self.generation,
                "idempotency_key": effect.idempotency_key,
            },
        )

    async def _defer(
        self,
        effect: Effect,
        observation_seq: int,
        *,
        required: bool,
        reason: str,
        strength: ActivationStrength = ActivationStrength.DEFER,
        futures: list[asyncio.Future] | None = None,
        merge: bool = False,
    ) -> None:
        """把激活意图放入唯一 pending 槽；merge 时与已有意图合并。"""
        batch_futures = list(futures or [])
        if merge and self._pending is not None:
            self._pending = self._merged_pending(
                self._pending,
                effect,
                observation_seq,
                required=required,
                reason=reason,
                strength=strength,
                futures=batch_futures,
                triggers=(effect,),
                enqueued_at=time.monotonic(),
            )
        else:
            await self._clear_pending("superseded")
            self._pending = self._merged_pending(
                None,
                effect,
                observation_seq,
                required=required,
                reason=reason,
                strength=strength,
                futures=batch_futures,
                triggers=(effect,),
                enqueued_at=time.monotonic(),
            )
        self._record_pending(self._pending)
        await self._events.emit(
            ActivationDeferred(self.id, effect, reason, required)
        )

    def _merged_pending(
        self,
        existing: PendingActivation | None,
        trigger: Effect,
        observation_seq: int,
        *,
        required: bool,
        reason: str,
        strength: ActivationStrength,
        futures: list[asyncio.Future],
        triggers: tuple[Effect, ...],
        enqueued_at: float,
    ) -> PendingActivation:
        """构造合并后的 pending 批次；existing 为 None 时新建。"""
        if existing is None:
            return PendingActivation(
                trigger=trigger,
                meta=dict(trigger.meta),
                observation_seq=observation_seq,
                required=required,
                reason=reason,
                enqueued_at=enqueued_at,
                triggers=triggers,
                futures=list(futures),
                strength=strength,
            )
        merged_futures = existing.all_futures()
        merged_futures.extend(
            future for future in futures if future not in merged_futures
        )
        return PendingActivation(
            trigger=trigger,
            meta=dict(trigger.meta),
            observation_seq=max(existing.observation_seq, observation_seq),
            required=existing.required or required,
            reason=reason,
            enqueued_at=min(existing.enqueued_at, enqueued_at),
            triggers=(*existing.triggers, *triggers),
            futures=merged_futures,
            strength=max_strength(existing.strength, strength),
        )

    def _record_pending(self, pending: PendingActivation | None) -> None:
        """把当前 pending 批次写成可恢复记录。"""
        if pending is None:
            return
        self.runtime._append_record(
            "activation_pending",
            {
                "role_id": self.id,
                "trigger": pending.trigger,
                "observation_seq": pending.observation_seq,
                "required": pending.required,
                "strength": pending.strength.value,
                "enqueued_at": pending.enqueued_at,
                "reason": pending.reason,
                "idempotency_key": pending.trigger.idempotency_key,
                "meta": dict(pending.meta),
            },
        )

    async def _clear_pending(self, reason: str) -> None:
        """丢弃当前 pending，并以 None 结束全部调用方回执。"""
        pending = self._pending
        if pending is None:
            return
        self._pending = None
        self.runtime._append_record(
            "activation_pending_cleared",
            {"role_id": self.id, "reason": reason},
        )
        for future in pending.all_futures():
            if not future.done():
                future.set_result(None)
        await self._events.emit(
            ActivationDropped(self.id, pending.trigger, reason)
        )

    # -- 发票与结算 ------------------------------------------------------
    def _admit(
        self,
        effect: Effect,
        observation_seq: int,
        futures: list[asyncio.Future],
        *,
        strength: ActivationStrength = ActivationStrength.DEFER,
        enqueued_at: float | None = None,
    ) -> AdmissionTicket:
        """发放取餐票并提交给调度器；所有调用方共享叫号后的结果。"""
        self.bump_generation()
        token = self._runtime.new_turn_token(
            self.id,
            self.generation,
            str(effect.meta.get("trace_id", "")),
        )
        ticket = AdmissionTicket(
            role_id=self.id,
            token=token,
            trigger=effect,
            observation_seq=observation_seq,
            meta=dict(effect.meta),
            enqueued_at=(
                enqueued_at if enqueued_at is not None else time.monotonic()
            ),
        )
        self._ticket = ticket
        self.runtime._append_record(
            "turn_ticket",
            {
                "role_id": self.id,
                "turn_id": ticket.ticket_id,
                "ticket_id": ticket.ticket_id,
                "trace_id": ticket.token.trace_id,
                "trigger": effect,
                "observation_seq": observation_seq,
                "strength": strength.value,
                "enqueued_at": ticket.enqueued_at,
                "meta": dict(effect.meta),
            },
        )
        task = asyncio.create_task(self._execute(ticket, list(futures)))
        self._ticket_tasks.add(task)
        task.add_done_callback(self._ticket_tasks.discard)
        return ticket

    async def _execute(
        self, ticket: AdmissionTicket, futures: list[asyncio.Future]
    ) -> None:
        """等待叫号并把 Turn 结果写回全部回执；settle 后结算 pending。

        _admit 到 scheduler.schedule 之间存在取消窗口，若票已标记取消则跳过入队，
        发 TicketCanceled 并以 None 落地回执；wait_idle 等待本任务，不能只查队列。
        """
        cancel_reason = self._cancelled_tickets.get(ticket.ticket_id)
        if cancel_reason is not None:
            self._record_ticket_canceled(ticket.ticket_id, cancel_reason)
            await self._events.emit(
                TicketCanceled(self.id, ticket.ticket_id, cancel_reason)
            )
            await self._finish_ticket(ticket, futures, None)
            return
        result: TurnResult | None = None
        try:
            result = await self._scheduler.schedule(
                ticket, executor=self._run_ticket
            )
        except QueueFullError as exc:
            await self._drop_queue_full(ticket, exc)
        except Exception:
            log.exception("[%s] 取餐票执行失败", self.id)
        finally:
            await self._finish_ticket(ticket, futures, result)

    async def _drop_queue_full(
        self, ticket: AdmissionTicket, error: QueueFullError
    ) -> None:
        """排队上限拒绝：写撤票事实、输入丢弃事实，并结束回执。"""
        log.warning(
            "[%s] 取餐票因队列背压丢弃: %s", self.id, error.reason
        )
        self._record_ticket_canceled(ticket.ticket_id, error.reason)
        await self._events.emit(
            TicketCanceled(self.id, ticket.ticket_id, error.reason)
        )
        await self.runtime._drop_inbound(ticket.trigger, error.reason)

    async def _finish_ticket(
        self,
        ticket: AdmissionTicket,
        futures: list[asyncio.Future],
        result: TurnResult | None,
    ) -> None:
        """清理当前票并落定全部回执；仅当票仍属本节点时放行 pending。"""
        self._cancelled_tickets.pop(ticket.ticket_id, None)
        current = self._ticket is ticket
        if current:
            self._ticket = None
        for future in futures:
            if not future.done():
                future.set_result(result)
        if current:
            await self._release_pending(result)

    def _create_turn(self, ticket: AdmissionTicket) -> Turn:
        """创建执行回合；扩展可替换 Turn 子类。"""
        return Turn(self, ticket)

    async def _run_ticket(
        self, ticket: AdmissionTicket
    ) -> TurnResult | None:
        """叫号：创建 Turn，执行到 settle，并记录知识水位。"""
        turn = self._create_turn(ticket)
        self._active_turn = turn
        try:
            return await turn.execute()
        finally:
            self._last_turn = turn
            self._knowledge_upto = max(
                self._knowledge_upto, turn.knowledge_upto
            )
            if self._active_turn is turn:
                self._active_turn = None

    async def _release_pending(
        self, result: TurnResult | None = None
    ) -> None:
        """settle 后结算 pending：合并已见意图，其余用最新视图再裁决一次。

        任何意图只要被刚结束的 Turn 看过（observation_seq≤knowledge_upto）就
        视为"已在当前回合使用"，回执落当前结果，不再重复开回合；未看过的必跑
        意图直接出票，可选意图走角色策略二次判断（可因最新上下文决定不开口）。
        """
        pending = self._pending
        if pending is None:
            return
        self._pending = None
        self.runtime._append_record(
            "activation_pending_cleared",
            {"role_id": self.id, "reason": "released"},
        )
        if (
            pending.observation_seq > 0
            and pending.observation_seq <= self._knowledge_upto
        ):
            await self._events.emit(
                ActivationMerged(self.id, pending.trigger, "knowledge_seen")
            )
            for future in pending.all_futures():
                if not future.done():
                    future.set_result(result)
            return
        strength = pending.strength
        if not pending.required:
            decision = await self._decide_activation(
                pending.trigger, recheck=True
            )
            if not decision.activate:
                await self._events.emit(
                    ActivationDropped(
                        self.id,
                        pending.trigger,
                        decision.reason or "settle_rejected",
                    )
                )
                for future in pending.all_futures():
                    if not future.done():
                        future.set_result(None)
                return
            strength = max_strength(strength, decision.strength)
        if not self.enabled or not self._roles.has(self.id):
            for future in pending.all_futures():
                if not future.done():
                    future.set_result(None)
            return
        if self.busy:
            # decide 让出控制权期间新输入可能已出票或建立新 pending；
            # 把本批次重新合并进唯一 pending，等下一次 settle 结算，
            # 保持单票不变量。
            self._pending = self._merged_pending(
                self._pending,
                pending.trigger,
                pending.observation_seq,
                required=pending.required,
                reason=pending.reason or "settle_redeferred",
                strength=strength,
                futures=pending.all_futures(),
                triggers=pending.triggers or (pending.trigger,),
                enqueued_at=pending.enqueued_at,
            )
            self._record_pending(self._pending)
            await self._events.emit(
                ActivationDeferred(
                    self.id,
                    pending.trigger,
                    "settle_redeferred",
                    self._pending.required,
                )
            )
            return
        self._admit(
            pending.trigger,
            pending.observation_seq,
            pending.all_futures(),
            strength=strength,
            enqueued_at=pending.enqueued_at,
        )

    # -- 取消与关闭 ------------------------------------------------------
    def _mark_ticket_cancelled(self, reason: str) -> None:
        """标记当前取餐票，覆盖发票后尚未进入调度器的取消窗口。"""
        if self._ticket is not None:
            self._cancelled_tickets[self._ticket.ticket_id] = reason

    def _record_ticket_canceled(self, ticket_id: str, reason: str) -> None:
        """把撤票写成记录，避免重启把已取消的票当成未完成工作。"""
        self.runtime._append_record(
            "ticket_canceled",
            {
                "role_id": self.id,
                "ticket_id": ticket_id,
                "reason": reason,
            },
        )

    async def _cancel_queued(self, reason: str) -> list[str]:
        """撤销调度器中的排队票，并记录与广播每张票。"""
        canceled = self._scheduler.cancel_queued(self.id)
        for ticket_id in canceled:
            self._record_ticket_canceled(ticket_id, reason)
            await self._events.emit(
                TicketCanceled(self.id, ticket_id, reason)
            )
        return canceled

    async def cancel(
        self, reason: str = "canceled", *, scope: str = "all"
    ) -> list[str]:
        """取消排队票与提交前 Turn；scope=all 时同时清 pending 与回执。"""
        if scope not in ("all", "turn"):
            raise ValueError("cancel scope 必须是 all/turn")
        self.bump_generation()
        self._mark_ticket_cancelled(reason)
        if scope == "all":
            await self._clear_pending(reason)
        canceled = await self._cancel_queued(reason)
        turn = self._active_turn
        if turn is not None:
            outcome = turn.cancel(reason)
            if outcome == "too_late":
                await self._events.emit(
                    CancelTooLate(self.id, turn.token.turn_id, reason)
                )
        return canceled

    async def abort_turn(
        self,
        reason: str = "aborted",
        *,
        timeout: float | None = None,
    ) -> TurnAbortOutcome:
        """主动关闭本节点的排队票与活跃 Turn，不处理 pending。

        提交前取消会发 TurnAborted；提交后只能等收尾并返回 compensated。
        超时只报告 timeout，不假装已经停止；调用方可稍后再次等待。
        """
        self.bump_generation()
        self._mark_ticket_cancelled(reason)
        await self._cancel_queued(reason)
        turn = self._active_turn
        if turn is None:
            return TurnAbortOutcome.NO_TURN
        turn.cancel(reason)
        try:
            if timeout is None:
                await turn.settled
            else:
                await asyncio.wait_for(
                    asyncio.shield(turn.settled), timeout
                )
        except asyncio.TimeoutError:
            return TurnAbortOutcome.TIMEOUT
        return (
            TurnAbortOutcome.COMPENSATED
            if turn.committed
            else TurnAbortOutcome.ABORTED
        )

    def restart_from_recovery(
        self,
        trigger: Effect,
        observation_seq: int = 0,
        *,
        strength: ActivationStrength = ActivationStrength.DEFER,
        origin_turn_id: str = "",
    ) -> None:
        """启动对账选择重开时，按已记录的触发重新发票。"""
        if not self.enabled or not self._roles.has(self.id):
            return
        if self.busy or self._pending is not None:
            return
        if origin_turn_id:
            trigger = replace(
                trigger,
                meta={**trigger.meta, "origin_turn_id": origin_turn_id},
            )
        self._admit(
            trigger,
            observation_seq,
            [],
            strength=strength,
        )

    async def drain(
        self, reason: str = "closing", timeout_seconds: float | None = None
    ) -> None:
        """停止接收新工作，撤排队票与 pending，等活跃 Turn 自然收尾。

        活跃 Turn 是关闭前的最后一件事：默认等它提交/交付/失败；超过
        `timeout_seconds` 才取消。观察与 effect 入口由 `enabled=False` 先拒绝，
        调度中的票和 pending 不进入下一回合。
        """
        self.enabled = False
        if self._active_turn is None:
            self._mark_ticket_cancelled(reason)
        await self._clear_pending(reason)
        await self._cancel_queued(reason)
        turn = self._active_turn
        if turn is None:
            return
        try:
            if timeout_seconds is None:
                await turn.settled
            else:
                await asyncio.wait_for(
                    asyncio.shield(turn.settled), timeout_seconds
                )
        except asyncio.TimeoutError:
            outcome = turn.cancel(reason)
            if outcome == "too_late":
                await self._events.emit(
                    CancelTooLate(self.id, turn.token.turn_id, reason)
                )
            await turn.settled

    # -- 收敛与观测 ------------------------------------------------------
    async def wait_idle(self) -> None:
        """等待排队票、活跃 Turn 与 pending 结算全部落地。"""
        while True:
            pending = [task for task in self._ticket_tasks if not task.done()]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
                continue
            if self.busy:
                await asyncio.sleep(0)
                continue
            if self._pending is not None:
                # 无在途票却仍有 pending：就地结算，避免孤儿意图卡住收敛。
                await self._release_pending()
                continue
            return

    async def _wait_running(self) -> None:
        """等待当前活跃 Turn settle；不等待排队票。"""
        while self._active_turn is not None:
            await self._active_turn.settled
            await asyncio.sleep(0)

    def snapshot(self) -> dict:
        """返回账本、票、pending 与活跃 Turn 的可观测快照。"""
        turn = self._active_turn
        return {
            "role_id": self.id,
            "enabled": self.enabled,
            "generation": self.generation,
            "slot_state": self.slot_state.value,
            "phase": self.phase.value,
            "turn_id": turn.token.turn_id if turn is not None else "",
            "ticket_id": self._ticket.ticket_id if self._ticket else "",
            "pending": (
                {
                    "required": self._pending.required,
                    "observation_seq": self._pending.observation_seq,
                    "reason": self._pending.reason,
                }
                if self._pending is not None
                else None
            ),
            "knowledge_upto": self._knowledge_upto,
        }
