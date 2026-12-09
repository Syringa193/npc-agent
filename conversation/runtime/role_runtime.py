"""角色的准入账本：观察记录、pending、取餐票与叫号后的 Turn。

每个角色只有一个准入账本和至多一个活跃 Turn。所有改变节点的请求都以
Effect 到达 `receive_effect`，由注册的 handler 执行；每节点接收入口串行
（asyncio.Lock），保证并发效果 last-wins 且账本不被破坏。

三条硬规则：
- 先记录后排队：perceive handler 先写观察入历史，再评估激活；
- pending 只属于准入账本：忙时的软/硬意图由账本统一保存，settle 后结算；
- 叫号后执行状态归 Turn；未 settle 前不得发放下一张票。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from conversation.effects import EffectRegistry
from conversation.scheduler import QueueFullError
from conversation.role.types import (
    HistoryEntry,
    HistoryObservation,
    RoleCard,
    RolePatch,
    RoleWriter,
    TurnPhase,
)
from conversation.turn_events import (
    ActivationDeferred,
    ActivationDropped,
    ActivationMerged,
    CancelTooLate,
    EffectApplied,
    EffectRejected,
    RolePatchCommitted,
    ObservationRecorded,
    TicketCanceled,
    ActivationDecided,
)
from conversation.types import (
    Activation,
    ActivationContext,
    ActivationDecision,
    AdmissionTicket,
    Effect,
    EffectReceipt,
    EffectResult,
    EventStream,
    SlotState,
    TurnAbortOutcome,
    TurnResult,
)

from .turn import Turn

if TYPE_CHECKING:
    from conversation.activation.binding import ActivationBindings
    from conversation.plugins.precommit import PrecommitChain
    from conversation.role.manager import RoleManager
    from conversation.role.types import RoleView
    from conversation.runtime import SingleRuntime
    from conversation.scheduler import Scheduler

log = logging.getLogger(__name__)


@dataclass
class PendingActivation:
    """账本持有的唯一忙时意图批次：多个触发合并，settle 时统一裁决。

    trigger 是最近一次触发（用于尾部渲染）；triggers 保留合并进来的全部触发。
    futures 是所有调用方的回执，出票时共享同一回合结果，丢弃时统一落 None。
    required=True 表示必定运行（来自 FORCE）：即使已被刚结束的 Turn 看到也要
    再跑一轮；required=False 是软待定，可被知识水位合并或按策略否决。
    observation_seq 取最大水位，enqueued_at 取最早时间供 aging 使用。
    """

    trigger: Effect
    triggers: tuple[Effect, ...] = ()
    meta: dict[str, Any] = field(default_factory=dict)
    observation_seq: int = 0
    required: bool = False
    reason: str = ""
    enqueued_at: float = field(default_factory=time.monotonic)
    futures: list[asyncio.Future] = field(default_factory=list)

    def all_futures(self) -> list[asyncio.Future]:
        """返回全部需要落定的调用方回执副本。"""
        return list(self.futures)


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
        activation: "ActivationBindings",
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
        self._reported_ticket_cancels: set[str] = set()
        self._active_turn: Turn | None = None
        self._last_turn: Turn | None = None
        self._ticket_tasks: set[asyncio.Task] = set()
        self._knowledge_upto = 0
        self._idle_event = asyncio.Event()
        self._settling = False
        self._cancel_epoch = 0
        self._cancel_cause = ""
        self._pending_epoch = 0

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
    def idle(self) -> bool:
        """是否没有需要等待的工作：活跃 Turn、在途结算与可执行票都算忙。

        只被 READY 规则持留的票不阻塞收敛；单独的 pending（含启动恢复出的
        孤儿意图）也不阻塞，它不会自己运行，等下一条输入或显式处理。
        """
        if self._active_turn is not None or self._settling:
            return False
        ticket = self._ticket
        if ticket is None:
            return True
        return self._scheduler.is_held(ticket.ticket_id)

    @property
    def phase(self) -> TurnPhase:
        """活跃回合的观测相位；无回合时为 IDLE。"""
        if self._active_turn is None:
            return TurnPhase.IDLE
        return self._active_turn.phase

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

    # -- 账本内部 --------------------------------------------------------
    def bump_generation(self) -> int:
        """递增并返回本节点的准入代号。"""
        self.generation += 1
        return self.generation

    def _notify_idle(self) -> None:
        """唤醒等待账本收敛的协程；每次通知换一个新事件避免丢唤醒。"""
        event = self._idle_event
        self._idle_event = asyncio.Event()
        event.set()

    # -- 可继承的骨架 ----------------------------------------------------
    async def _apply_effect(self, effect: Effect) -> EffectResult | None:
        """异步分发 effect 到 handler；扩展可覆盖注册表或增加分支。"""
        return await self._effects.apply(self, effect)

    def _trigger_for(self, effect: Effect) -> dict:
        """返回效果携带的开放触发载荷，并为可见来源补充 source_id。

        听众回合会从历史中排除触发观察，历史里“谁对你说”的渲染不会进入
        上下文；这里只在可见时写入来源，让模型知道是谁在说话/发送输入。
        匿名定向发言与不识别来源保持不补充，避免破坏悄悄话。
        """
        data = dict(effect.data)
        source = effect.source_id
        if source:
            anonymous = (
                effect.meta.get("visible") is False
                if effect.kind == "speech"
                else effect.meta.get("identified") is False
            )
            if not anonymous:
                data.setdefault("source_id", source)
        return data

    async def _decide_activation(
        self, effect: Effect, *, recheck: bool = False
    ) -> ActivationDecision:
        """把触发上下文交给角色激活入口，由 activation 完成裁决。"""
        context = self._activation_context(effect)
        if recheck:
            context = ActivationContext(
                trigger=context.trigger,
                role=context.role,
                current_ticket=context.current_ticket,
                recheck=True,
            )
        return await self._activation.decide(self.id, context)

    async def _after_commit(self, event: RolePatchCommitted) -> None:
        """提交后的扩展钩子；默认不做任何事。"""
        return None

    # -- effect 唯一入口 -------------------------------------------------
    async def send_effect(self, effect: Effect) -> EffectReceipt | None:
        """把回合内 effect 交给投递层；成功不回执，失败才返回原因。

        源节点不等待目标回合；投递是否触发目标开工由目标自己决定。成功返回
        None，失败返回未受理回执，调用方只把它当作投递失败通知。
        """
        receipt = await self._runtime.deliver_effect(effect, wait=False)
        return None if receipt.accepted else receipt

    async def receive_effect(
        self, effect: Effect, *, wait: bool = True
    ) -> EffectReceipt:
        """接收一条效果；观察写入串行，裁决与广播在锁外进行。"""
        internal_cancel = (
            effect.kind == "cancel"
            and effect.meta.get("runtime_internal") is True
        )
        # 锁外快速拒绝已关闭节点；锁内还会再查一次以关闭并发竞态。
        if not self.enabled and not internal_cancel:
            return EffectReceipt(False, "target_disabled")
        current = self.current_ticket
        turn_id = current.token.turn_id if current is not None else ""
        if effect.source_id and effect.source_id == effect.target_id:
            return await self._reject_effect(effect, turn_id, "self_target")
        if effect.kind == "cancel":
            # cancel 是控制命令：所有来源都绕过入口锁，避免事件观察者回投时死锁。
            if not self._roles.has(self.id):
                return EffectReceipt(False, "missing_role")
            if internal_cancel:
                scope = effect.meta.get("cancel_scope", "all")
                if scope not in ("all", "turn"):
                    scope = "all"
                canceled = await self.cancel(
                    effect.reason or "canceled", scope=scope
                )
                result = EffectResult(False, "canceled", tuple(canceled))
            else:
                try:
                    result = await self._apply_effect(effect)
                except Exception:
                    log.exception("[%s] cancel handler 失败", self.id)
                    return await self._reject_effect(
                        effect, turn_id, "handler_error"
                    )
                if result is None:
                    return await self._reject_effect(
                        effect, turn_id, "unknown_kind"
                    )
            await self._events.emit(
                EffectApplied(
                    effect,
                    request_work=result.request_work,
                    detail=result.detail,
                )
            )
            return EffectReceipt(True, result.reason)

        error_reason = ""
        async with self._lock:
            if not self.enabled:
                return EffectReceipt(False, "target_disabled")
            if not self._roles.has(self.id):
                return EffectReceipt(False, "missing_role")
            epoch = self._cancel_epoch
            before_view = self._roles.view(self.id)
            before_seq = before_view.last_seq if before_view is not None else 0
            try:
                result = await self._apply_effect(effect)
            except Exception:
                log.exception("[%s] effect handler 失败: %s", self.id, effect.kind)
                error_reason = "handler_error"
                result = None
            if result is None and not error_reason:
                error_reason = "unknown_kind"
            after_view = self._roles.view(self.id)
            after_seq = after_view.last_seq if after_view is not None else 0
            observation_seq = after_seq if after_seq > before_seq else 0
        if error_reason:
            return await self._reject_effect(effect, turn_id, error_reason)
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
        future, reason, events = await self._request_activation(
            effect, observation_seq, epoch
        )
        for event in events:
            await self._events.emit(event)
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

    def update_card(
        self,
        updates: dict,
        *,
        writer: RoleWriter = RoleWriter.PLUGIN,
    ) -> tuple[str, ...] | None:
        """把 effect/管理性卡映射经写入边界交给角色字段写入口。

        卡/配置与观察一样实时生效：活跃 Turn 的下一次模型请求会读到新卡。
        关闭中的节点拒绝更新；空映射不写入。effect handler 默认按插件边界，
        管理性更新由 Runtime 显式传 HOST。
        """
        if not self.enabled or not self._roles.has(self.id):
            return None
        accepted = tuple(
            key for key in updates if key in RoleCard.PATCHABLE_FIELDS
        )
        patch = RolePatch.from_card_mapping(updates)
        if not patch.updates:
            return ()
        self._roles.apply(self.id, patch, writer=writer)
        return accepted

    # -- 激活裁决与暂缓 --------------------------------------------------
    async def _request_activation(
        self, effect: Effect, observation_seq: int, epoch: int
    ) -> tuple[asyncio.Future | None, str, tuple[object, ...]]:
        """裁决 → 账本段 → 发票或合并 pending；返回 future、原因与待广播事件。

        激活策略与全局闸门在锁外等待，避免慢策略阻塞取消和事件观察者；裁决
        回来后重新检查取消纪元，只在账本锁内修改 pending/票/generation。
        调用方负责在锁外广播返回的事件。
        """
        events: list[object] = []
        if not self._roles.has(self.id):
            return None, "missing_role", ()
        if effect.activation is Activation.NEVER:
            return None, "record_only", ()
        required = effect.activation is Activation.FORCE
        busy = self.busy
        if required:
            reason = "forced"
        elif busy:
            gate = await self._activation.gate(self._activation_context(effect))
            if not gate.activate:
                async with self._lock:
                    self._record_admission(
                        False,
                        effect,
                        observation_seq,
                        required=False,
                        reason=gate.reason,
                    )
                events.append(
                    ActivationDecided(
                        self.id, effect, False, gate.reason or "gate_rejected"
                    )
                )
                return None, gate.reason or "gate_rejected", tuple(events)
            reason = gate.reason or "gate_passed"
        else:
            decision = await self._decide_activation(effect)
            if not decision.activate:
                async with self._lock:
                    self._record_admission(
                        False,
                        effect,
                        observation_seq,
                        required=False,
                        reason=decision.reason,
                    )
                events.append(
                    ActivationDecided(
                        self.id,
                        effect,
                        False,
                        decision.reason or "gate_rejected",
                    )
                )
                return None, decision.reason or "gate_rejected", tuple(events)
            reason = decision.reason or "activated"

        async with self._lock:
            if not self.enabled or not self._roles.has(self.id):
                return None, "missing_role", ()
            if self._cancel_epoch != epoch:
                # 裁决期间发生了取消：观察保留，但不再为新意图出票。
                return None, "canceled", ()
            busy = self.busy
            self._record_admission(
                True,
                effect,
                observation_seq,
                required=required,
                reason=reason,
            )
            future = asyncio.get_running_loop().create_future()
            if busy:
                deferred_reason = "deferred" if not required else "queued"
                events.extend(
                    self._defer_state(
                        effect,
                        observation_seq,
                        required=required,
                        reason=reason or deferred_reason,
                        futures=[future],
                    )
                )
                events.append(
                    ActivationDecided(
                        self.id,
                        effect,
                        True,
                        reason or deferred_reason,
                    )
                )
                cancel_outcome = "queued" if required else "deferred"
                if required and self._active_turn is None:
                    # 忙但没有活跃 Turn：旧票尚未叫号，换票让新必跑工作重新出票。
                    events.extend(
                        self._supersede_ticket_state("superseded")
                    )
                elif required and effect.preempt:
                    turn = self._active_turn
                    if turn is not None:
                        outcome = turn.cancel("interrupted")
                        if outcome == "too_late":
                            cancel_outcome = "too_late"
                            events.append(
                                CancelTooLate(
                                    self.id, turn.token.turn_id, "too_late"
                                )
                            )
                        elif outcome == "canceled":
                            cancel_outcome = "interrupted"
                        else:
                            cancel_outcome = "queued"
                return future, cancel_outcome, tuple(events)
            pending = self._pending
            if pending is not None and (pending.required or required):
                # 空闲时仍有硬 pending（例如 abort/cancel(turn) 保留的批次）：
                # 新输入与它合并成一个必跑回合，不能像软意图一样被取代丢弃。
                merged = self._merged_pending(
                    pending,
                    effect,
                    observation_seq,
                    required=pending.required or required,
                    reason=reason or "activated",
                    futures=[future],
                    triggers=(effect,),
                    enqueued_at=time.monotonic(),
                )
                self._pending = None
                self._pending_epoch = self._cancel_epoch
                self.runtime._append_record(
                    "activation_pending_cleared",
                    {"role_id": self.id, "reason": "admitted"},
                )
                events.append(
                    ActivationDecided(
                        self.id,
                        effect,
                        True,
                        reason or "activated",
                    )
                )
                self._admit(
                    merged.trigger,
                    merged.observation_seq,
                    merged.all_futures(),
                    required=merged.required,
                    enqueued_at=merged.enqueued_at,
                    meta=merged.meta,
                )
                return future, "activated", tuple(events)
            events.extend(self._clear_pending_state("superseded"))
            events.append(
                ActivationDecided(
                    self.id,
                    effect,
                    True,
                    reason or "activated",
                )
            )
            self._admit(
                effect,
                observation_seq,
                [future],
                required=required,
            )
            return future, "activated", tuple(events)

    def _activation_context(self, effect: Effect) -> ActivationContext:
        """构造激活策略看到的上下文快照。"""
        current = self.current_ticket
        return ActivationContext(
            trigger=effect,
            role=self._roles.view(self.id),
            current_ticket=current,
        )

    def _record_admission(
        self,
        activated: bool,
        effect: Effect,
        observation_seq: int,
        *,
        required: bool,
        reason: str,
    ) -> None:
        """把一次准入裁决写成可恢复的记录事实。"""
        self.runtime._append_record(
            "activation_decided",
            {
                "role_id": self.id,
                "activated": activated,
                "required": required,
                "preempt": effect.preempt,
                "reason": reason or effect.reason,
                "trigger": effect,
                "observation_seq": observation_seq,
                "enqueued_at": time.monotonic(),
                "generation": self.generation,
                "idempotency_key": effect.idempotency_key,
            },
        )

    def _defer_state(
        self,
        effect: Effect,
        observation_seq: int,
        *,
        required: bool,
        reason: str,
        futures: list[asyncio.Future] | None = None,
    ) -> list[object]:
        """在账本段内把触发合并进唯一 pending，返回需要延后广播的事件。"""
        self._pending = self._merged_pending(
            self._pending,
            effect,
            observation_seq,
            required=required,
            reason=reason,
            futures=list(futures or []),
            triggers=(effect,),
            enqueued_at=time.monotonic(),
        )
        self._pending_epoch = self._cancel_epoch
        self._record_pending(self._pending)
        return [ActivationDeferred(self.id, effect, reason, required)]

    @staticmethod
    def _merge_audience_meta(meta: dict, previous: dict) -> None:
        """合并两个触发的定向受众：取交集，任一方要求匿名即匿名。

        pending 只产生一个回合，合并后的输出不能扩大任何请求的听众；公开
        与定向合并时保留定向集合，两个不同的定向集合交集为空则静默扇出。
        """
        if "audience" not in meta and "audience" not in previous:
            return
        previous_targets = previous.get("audience")
        current_targets = meta.get("audience")
        if previous_targets is None:
            merged = current_targets
        elif current_targets is None:
            merged = previous_targets
        else:
            previous_set = set(previous_targets)
            merged = tuple(
                target for target in current_targets
                if target in previous_set
            )
        previous_visible = (
            True
            if previous_targets is None
            else previous.get("audience_visible") is True
        )
        current_visible = (
            True
            if current_targets is None
            else meta.get("audience_visible") is True
        )
        if merged is not None:
            meta["audience"] = merged
            meta["audience_visible"] = (
                previous_visible and current_visible
            )

    @staticmethod
    def _merge_speech_meta(meta: dict, previous: dict) -> None:
        """合并 pending 批次的传播控制：深度取最小，NEVER 优先。

        一次合并只产生一个回复，传播范围不能比任一请求更宽；听众反应按
        只听 > 必须回 > 可回 的保守顺序合并，任一方要求 NEVER 即静默。
        """
        limits = [
            value
            for value in (
                previous.get("max_depth"),
                meta.get("max_depth"),
            )
            if isinstance(value, int)
            and not isinstance(value, bool)
            and value >= 0
        ]
        if limits:
            meta["max_depth"] = min(limits)
        activations: list[Activation] = []
        for source in (previous, meta):
            if "speech_activation" not in source:
                continue
            raw = source.get("speech_activation")
            if isinstance(raw, Activation):
                activations.append(raw)
                continue
            try:
                activations.append(Activation(raw))
            except (TypeError, ValueError):
                continue
        if not activations:
            return
        if Activation.NEVER in activations:
            activation = Activation.NEVER
        elif Activation.FORCE in activations:
            activation = Activation.FORCE
        else:
            activation = Activation.AUTO
        meta["speech_activation"] = activation

    def _merged_pending(
        self,
        existing: PendingActivation | None,
        trigger: Effect,
        observation_seq: int,
        *,
        required: bool,
        reason: str,
        futures: list[asyncio.Future],
        triggers: tuple[Effect, ...],
        enqueued_at: float,
        meta: dict | None = None,
    ) -> PendingActivation:
        """构造合并后的 pending 批次；existing 为 None 时新建。"""
        merged_meta = dict(trigger.meta if meta is None else meta)
        if existing is None:
            return PendingActivation(
                trigger=trigger,
                meta=merged_meta,
                observation_seq=observation_seq,
                required=required,
                reason=reason,
                enqueued_at=enqueued_at,
                triggers=triggers,
                futures=list(futures),
            )
        self._merge_audience_meta(merged_meta, existing.meta)
        self._merge_speech_meta(merged_meta, existing.meta)
        merged_futures = existing.all_futures()
        merged_futures.extend(
            future for future in futures if future not in merged_futures
        )
        return PendingActivation(
            trigger=trigger,
            meta=merged_meta,
            observation_seq=max(existing.observation_seq, observation_seq),
            required=existing.required or required,
            reason=reason,
            enqueued_at=min(existing.enqueued_at, enqueued_at),
            triggers=(*existing.triggers, *triggers),
            futures=merged_futures,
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
                "enqueued_at": pending.enqueued_at,
                "reason": pending.reason,
                "idempotency_key": pending.trigger.idempotency_key,
                "meta": dict(pending.meta),
            },
        )

    def _clear_pending_state(self, reason: str) -> list[object]:
        """丢弃 pending 并结束回执；返回需要延后广播的事件。"""
        pending = self._pending
        if pending is None:
            return []
        self._pending = None
        self.runtime._append_record(
            "activation_pending_cleared",
            {"role_id": self.id, "reason": reason},
        )
        for future in pending.all_futures():
            if not future.done():
                future.set_result(None)
        return [ActivationDropped(self.id, pending.trigger, reason)]

    async def _clear_pending(self, reason: str) -> None:
        """丢弃当前 pending 并广播事实。"""
        for event in self._clear_pending_state(reason):
            await self._events.emit(event)

    # -- 发票与结算 ------------------------------------------------------
    def _admit(
        self,
        effect: Effect,
        observation_seq: int,
        futures: list[asyncio.Future],
        *,
        required: bool = False,
        enqueued_at: float | None = None,
        meta: dict | None = None,
    ) -> AdmissionTicket:
        """发放取餐票并提交给调度器；所有调用方共享叫号后的结果。

        meta 为空时沿用触发 effect 的工作元数据；pending 合并批次用合并后的
        元数据出票，并同步到 ticket.trigger，保证传播读到的受众/深度/反应档位
        与票据一致，不会退回到最后一次触发的值。
        """
        self.bump_generation()
        ticket_meta = dict(effect.meta if meta is None else meta)
        ticket_trigger = (
            effect
            if meta is None
            else replace(effect, meta=dict(ticket_meta))
        )
        token = self._runtime.new_turn_token(
            self.id,
            self.generation,
            str(ticket_meta.get("trace_id", "")),
        )
        ticket = AdmissionTicket(
            token=token,
            trigger=ticket_trigger,
            observation_seq=observation_seq,
            meta=ticket_meta,
            enqueued_at=(
                enqueued_at if enqueued_at is not None else time.monotonic()
            ),
            required=required,
        )
        self._ticket = ticket
        self._notify_idle()
        self.runtime._append_record(
            "turn_ticket",
            {
                "role_id": self.id,
                "turn_id": ticket.ticket_id,
                "ticket_id": ticket.ticket_id,
                "trace_id": ticket.token.trace_id,
                "trigger": ticket_trigger,
                "observation_seq": observation_seq,
                "required": required,
                "preempt": effect.preempt,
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
        发 TicketCanceled 并以 None 落地回执；账本收敛通过 idle 事件等待本任务。"""

        cancel_reason = self._cancelled_tickets.get(ticket.ticket_id)
        if cancel_reason is not None:
            if self._record_ticket_canceled(ticket.ticket_id, cancel_reason):
                await self._events.emit(
                    TicketCanceled(self.id, ticket.ticket_id, cancel_reason)
                )
            await self._finish_ticket(ticket, futures, None)
            return
        result: TurnResult | None = None
        try:
            result = await self._scheduler.schedule(
                ticket,
                executor=self._run_ticket,
                cancel_check=self._is_ticket_cancelled,
            )
            if result is None:
                cancel_reason = self._cancelled_tickets.get(ticket.ticket_id)
                if cancel_reason is not None and self._record_ticket_canceled(
                    ticket.ticket_id, cancel_reason
                ):
                    await self._events.emit(
                        TicketCanceled(
                            self.id, ticket.ticket_id, cancel_reason
                        )
                    )
        except QueueFullError as exc:
            await self._drop_queue_full(ticket, exc)
        except Exception:
            log.exception("[%s] 取餐票执行失败", self.id)
            reason = "scheduler_error"
            if self._record_ticket_canceled(ticket.ticket_id, reason):
                await self._events.emit(
                    TicketCanceled(self.id, ticket.ticket_id, reason)
                )
            await self.runtime._drop_inbound(ticket.trigger, reason)
        finally:
            await self._finish_ticket(ticket, futures, result)

    async def _drop_queue_full(
        self, ticket: AdmissionTicket, error: QueueFullError
    ) -> None:
        """排队上限拒绝：写撤票事实、输入丢弃事实，并结束回执。"""
        log.warning(
            "[%s] 取餐票因队列背压丢弃: %s", self.id, error.reason
        )
        if self._record_ticket_canceled(ticket.ticket_id, error.reason):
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
        self.runtime.clear_turn_audience(ticket.ticket_id)
        self._cancelled_tickets.pop(ticket.ticket_id, None)
        current = self._ticket is ticket
        if current:
            self._ticket = None
        for future in futures:
            if not future.done():
                future.set_result(result)
        if current:
            self._settling = True
            self._notify_idle()
            try:
                await self._release_pending(result)
            finally:
                self._settling = False
                self._notify_idle()
        else:
            self._notify_idle()

    def _create_turn(self, ticket: AdmissionTicket) -> Turn:
        """创建执行回合；扩展可替换 Turn 子类。"""
        return Turn(self, ticket)

    async def _run_ticket(
        self, ticket: AdmissionTicket
    ) -> TurnResult | None:
        """叫号：创建 Turn，执行到 settle，并记录知识水位。"""
        turn = self._create_turn(ticket)
        self._active_turn = turn
        self._notify_idle()
        try:
            self.runtime.apply_turn_audience(ticket)
            return await turn.execute()
        finally:
            self._last_turn = turn
            self._knowledge_upto = max(
                self._knowledge_upto, turn.knowledge_upto
            )
            if self._active_turn is turn:
                self._active_turn = None
            self._notify_idle()

    async def _release_pending(
        self, result: TurnResult | None = None
    ) -> None:
        """settle 后结算 pending：软意图可合并，必跑意图严格再跑一轮。

        软待定只要被刚结束的 Turn 看过（observation_seq≤knowledge_upto）就
        视为已使用，回执落当前结果；必跑（required）不受知识水位影响，必须
        出票。未看过的软意图走角色策略二次判断（可因最新上下文决定不开口）。

        二次裁决让出控制权期间可能发生取消或新输入：取消纪元变化时，
        cancel(all)/关闭丢弃批次，abort/turn 只把批次放回 pending 不立即出票。
        """
        pending = self._pending
        if pending is None:
            return
        epoch = self._pending_epoch
        self._pending = None
        self.runtime._append_record(
            "activation_pending_cleared",
            {"role_id": self.id, "reason": "released"},
        )
        cancel_cause = self._cancel_during(epoch)
        if cancel_cause:
            await self._settle_canceled_pending(pending, cancel_cause)
            return
        seen = (
            pending.observation_seq > 0
            and pending.observation_seq <= self._knowledge_upto
        )
        if seen and not pending.required:
            cancel_cause = self._cancel_during(epoch)
            if cancel_cause:
                await self._settle_canceled_pending(pending, cancel_cause)
                return
            await self._events.emit(
                ActivationMerged(self.id, pending.trigger, "knowledge_seen")
            )
            for future in pending.all_futures():
                if not future.done():
                    future.set_result(result)
            return
        if not pending.required:
            decision = await self._decide_activation(
                pending.trigger, recheck=True
            )
            cancel_cause = self._cancel_during(epoch)
            if cancel_cause:
                await self._settle_canceled_pending(pending, cancel_cause)
                return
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
        cancel_cause = self._cancel_during(epoch)
        if cancel_cause:
            await self._settle_canceled_pending(pending, cancel_cause)
            return
        if not self.enabled or not self._roles.has(self.id):
            for future in pending.all_futures():
                if not future.done():
                    future.set_result(None)
            return
        if self.busy:
            # decide 让出控制权期间新输入可能已出票或建立新 pending；
            # 把本批次重新合并进唯一 pending，等下一次 settle 结算，
            # 保持单票不变量。
            await self._remerge_pending(pending, "settle_redeferred")
            return
        self._admit(
            pending.trigger,
            pending.observation_seq,
            pending.all_futures(),
            required=pending.required,
            enqueued_at=pending.enqueued_at,
            meta=pending.meta,
        )

    def _cancel_during(self, epoch: int) -> str:
        """返回结算期间发生的取消类型；没有取消时返回空字符串。"""
        if self._cancel_epoch == epoch:
            return ""
        return self._cancel_cause or "all"

    async def _settle_canceled_pending(
        self, pending: PendingActivation, cause: str
    ) -> None:
        """按取消类型处置待结算批次：all/drain 丢弃，turn/abort 保留。"""
        if cause in ("all", "drain"):
            await self._events.emit(
                ActivationDropped(self.id, pending.trigger, cause)
            )
            for future in pending.all_futures():
                if not future.done():
                    future.set_result(None)
            return
        await self._remerge_pending(pending, "cancel_preserved")

    async def _remerge_pending(
        self, pending: PendingActivation, reason: str
    ) -> None:
        """把批次重新合并进唯一 pending 槽，等待下一次 settle 或新输入。"""
        self._pending = self._merged_pending(
            self._pending,
            pending.trigger,
            pending.observation_seq,
            required=pending.required,
            reason=pending.reason or reason,
            futures=pending.all_futures(),
            triggers=pending.triggers or (pending.trigger,),
            enqueued_at=pending.enqueued_at,
            meta=pending.meta,
        )
        self._pending_epoch = self._cancel_epoch
        self._record_pending(self._pending)
        await self._events.emit(
            ActivationDeferred(
                self.id,
                pending.trigger,
                reason,
                self._pending.required,
            )
        )

    # -- 取消与关闭 ------------------------------------------------------
    async def cancel(
        self, reason: str = "canceled", *, scope: str = "all"
    ) -> list[str]:
        """取消排队票与提交前 Turn；scope=all 时同时清 pending 与回执。"""
        if scope not in ("all", "turn"):
            raise ValueError("cancel scope 必须是 all/turn")
        self.bump_generation()
        self._cancel_epoch += 1
        self._cancel_cause = scope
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
        self._notify_idle()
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
        self._cancel_epoch += 1
        self._cancel_cause = "abort"
        self._mark_ticket_cancelled(reason)
        await self._cancel_queued(reason)
        self._notify_idle()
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

    async def drain(
        self, reason: str = "closing", timeout_seconds: float | None = None
    ) -> None:
        """停止接收新工作，撤排队票与 pending，等活跃 Turn 自然收尾。

        活跃 Turn 是关闭前的最后一件事：默认等它提交/交付/失败；超过
        `timeout_seconds` 才取消。票已被调度器取走但 Turn 尚未建立的窗口也会
        等待落地并受同一超时约束。观察与 effect 入口由 `enabled=False` 先拒绝，
        调度中的票和 pending 不进入下一回合。
        """
        self.enabled = False
        self._cancel_epoch += 1
        self._cancel_cause = "drain"
        if self._active_turn is None:
            self._mark_ticket_cancelled(reason)
        await self._clear_pending(reason)
        await self._cancel_queued(reason)
        self._notify_idle()
        turn = self._active_turn
        if turn is None:
            if self._ticket is not None:
                # 票可能已被调度器取走但 Turn 尚未建立；这段窗口同样受
                # drain_timeout 约束，不能直接返回让关闭无限等待。
                try:
                    if timeout_seconds is None:
                        await self.wait_idle()
                    else:
                        await asyncio.wait_for(
                            asyncio.shield(self.wait_idle()),
                            timeout_seconds,
                        )
                except asyncio.TimeoutError:
                    await self.cancel(reason)
                    await self.wait_idle()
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

    def _mark_ticket_cancelled(self, reason: str) -> None:
        """标记当前取餐票，覆盖发票后尚未进入调度器的取消窗口。"""
        if self._ticket is not None:
            self._cancelled_tickets[self._ticket.ticket_id] = reason

    def _is_ticket_cancelled(self, ticket_id: str) -> bool:
        """供调度器在真正入队前复查取消标记。"""
        return ticket_id in self._cancelled_tickets

    def _record_ticket_canceled(self, ticket_id: str, reason: str) -> bool:
        """把撤票写成记录；同一票只落一次，返回是否是首次记录。"""
        if ticket_id in self._reported_ticket_cancels:
            return False
        self._reported_ticket_cancels.add(ticket_id)
        self.runtime._append_record(
            "ticket_canceled",
            {
                "role_id": self.id,
                "ticket_id": ticket_id,
                "reason": reason,
            },
        )
        return True

    def _cancel_queued_state(
        self, reason: str
    ) -> tuple[list[str], list[object]]:
        """撤销排队票并返回被撤票号与待广播事件。"""
        canceled = self._scheduler.cancel_queued(self.id)
        events: list[object] = []
        for ticket_id in canceled:
            if self._record_ticket_canceled(ticket_id, reason):
                events.append(TicketCanceled(self.id, ticket_id, reason))
        return canceled, events

    def _supersede_ticket_state(self, reason: str) -> list[object]:
        """作废旧代次、标记当前票并撤销排队票，返回待广播事件。"""
        self.bump_generation()
        self._mark_ticket_cancelled(reason)
        _, events = self._cancel_queued_state(reason)
        return events

    async def _cancel_queued(self, reason: str) -> list[str]:
        """撤销调度器中的排队票，并记录与广播每张票。"""
        canceled, events = self._cancel_queued_state(reason)
        for event in events:
            await self._events.emit(event)
        return canceled

    # -- 恢复与终态 ------------------------------------------------------
    def restore_pending(
        self,
        trigger: Effect,
        observation_seq: int,
        *,
        required: bool,
        reason: str = "startup_reconcile",
        meta: dict | None = None,
    ) -> None:
        """启动对账把被悬空回合抑制的必跑 pending 重新登记进节点。

        在重开票之后调用：activation_pending 记录落在 turn_ticket 之后，
        持久折叠不会把 pending 清掉；重开回合 settle 时按正常路径放行。
        meta 为空时沿用 trigger 的工作元数据；合并批次用记录中保存的合并
        结果恢复定向受众。调用方回执跨崩溃不保留，工作本身必须继续。
        """
        if not self.enabled or self._pending is not None:
            return
        self._pending = PendingActivation(
            trigger=trigger,
            meta=dict(trigger.meta if meta is None else meta),
            observation_seq=observation_seq,
            required=required,
            reason=reason,
            triggers=(trigger,),
            futures=[],
        )
        self._pending_epoch = self._cancel_epoch
        self._record_pending(self._pending)

    def restart_from_recovery(
        self,
        trigger: Effect,
        observation_seq: int = 0,
        *,
        required: bool = False,
        origin_turn_id: str = "",
        meta: dict | None = None,
    ) -> None:
        """启动对账选择重开时，按已记录的触发重新发票。

        meta 为空时沿用 trigger 的工作元数据；恢复出的合并票用记录中保存
        的合并受众出票，避免重启后把定向发言退回公开。
        """
        if not self.enabled or not self._roles.has(self.id):
            return
        if self.busy or self._pending is not None:
            return
        ticket_meta = dict(trigger.meta if meta is None else meta)
        if origin_turn_id:
            trigger = replace(
                trigger,
                meta={**trigger.meta, "origin_turn_id": origin_turn_id},
            )
            ticket_meta["origin_turn_id"] = origin_turn_id
        self._admit(
            trigger,
            observation_seq,
            [],
            required=required,
            meta=ticket_meta,
        )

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
                        "reason": pending.reason,
                        "meta": dict(pending.meta),
                    }
                    if pending is not None
                    else None
                ),
            },
        )

    # -- 收敛与观测 ------------------------------------------------------
    async def wait_idle(self) -> None:
        """等待活跃 Turn、可执行票与在途结算落地。

        只被 READY 规则持留的票和不会自己运行的孤儿 pending 不阻塞收敛；
        发票后入队、叫号与结算都会触发角色或调度器事件，避免轮询。
        """
        while True:
            role_event = self._idle_event
            scheduler_event = self._scheduler.state_event
            if self.idle:
                return
            waiters = [
                asyncio.create_task(role_event.wait()),
                asyncio.create_task(scheduler_event.wait()),
            ]
            try:
                await asyncio.wait(
                    waiters, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                for task in waiters:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)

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
