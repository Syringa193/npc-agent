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
from typing import TYPE_CHECKING

from conversation.runtime.turn import Turn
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
from conversation.effects import EffectRegistry
from conversation.event_stream import EventStream
from conversation.role.types import HistoryEntry, INITIATE, TurnPhase, TurnToken
from conversation.types import (
    Activation,
    AdmissionTicket,
    ActivationContext,
    BusyContext,
    Effect,
    EffectReceipt,
    EffectResult,
    InitiateContext,
    PendingActivation,
    SlotState,
    TurnResult,
)

if TYPE_CHECKING:
    from conversation.plugins.policy_chains import (
        BusyPolicyChain,
        GateChain,
        PrecommitChain,
    )
    from conversation.role.manager import RoleManager
    from conversation.role.types import RoleView
    from conversation.runtime import SingleRuntime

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
        activation_gate: "GateChain",
        initiate_gate: "GateChain",
        busy_policy: "BusyPolicyChain",
        precommit_policy: "PrecommitChain",
        effect_registry: EffectRegistry,
        enabled: bool = True,
    ) -> None:
        """建立节点账本并保存其闸门、策略与事件依赖。"""
        self.id = role_id
        self.enabled = enabled
        self.generation = 0
        self._roles = roles
        self._runtime = runtime
        self._scheduler = runtime.scheduler
        self._events = events
        self._activation_gate = activation_gate
        self._initiate_gate = initiate_gate
        self._busy_policy = busy_policy
        self._precommit_policy = precommit_policy
        self._effects = effect_registry
        self._lock = asyncio.Lock()
        self._pending: PendingActivation | None = None
        self._ticket: AdmissionTicket | None = None
        self._cancelled_tickets: dict[str, str] = {}
        self._replacing = False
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
        """递增并返回本节点的准入版本。"""
        self.generation += 1
        return self.generation

    # -- 可继承的骨架 ----------------------------------------------------
    async def _apply_effect(self, effect: Effect) -> EffectResult | None:
        """异步分发 effect 到 handler；扩展可覆盖注册表或增加分支。"""
        return await self._effects.apply(self, effect)

    def _intent_kind_for(self, effect: Effect) -> str:
        """返回效果携带的显式回合意图。"""
        return effect.intent

    def _trigger_for(self, effect: Effect) -> dict:
        """返回效果携带的开放触发载荷。"""
        return effect.data

    async def _decide_activation(self, effect: Effect) -> Activation:
        """激活裁决；默认走 S1/S2 闸门链，返回三态。"""
        role = self._roles.view(self.id)
        current = self.current_ticket
        turn_id = current.token.turn_id if current is not None else ""
        intent_kind = self._intent_kind_for(effect)
        if effect.intent == INITIATE:
            return await self._initiate_gate.gate(
                InitiateContext(
                    role_id=self.id,
                    intent_kind=intent_kind,
                    goal=str(effect.data.get("goal", "")),
                    role=role,
                    trigger=effect,
                )
            )
        return await self._activation_gate.gate(
            ActivationContext(
                role_id=self.id,
                turn_id=turn_id,
                intent_kind=intent_kind,
                trigger=effect,
                role=role,
                current_ticket=current,
            )
        )

    async def _decide_busy(self, effect: Effect) -> str:
        """忙时策略；默认走准入策略链，返回 replace/defer。"""
        turn = self._active_turn
        stage = "running" if turn is not None else "queued"
        current = self.current_ticket
        return await self._busy_policy.decide(
            BusyContext(
                role_id=self.id,
                turn_id=current.token.turn_id if current is not None else "",
                intent_kind=self._intent_kind_for(effect),
                stage=stage,
                trigger=effect,
                role=self._roles.view(self.id),
                ticket=current,
                turn_phase=turn.phase if turn is not None else None,
                can_cancel=turn.can_cancel if turn is not None else False,
                pending=self._pending,
            )
        )

    async def _after_commit(self, event: HistoryCommitted) -> None:
        """提交后的扩展钩子；默认不做任何事。"""
        return None

    # -- effect 唯一入口 -------------------------------------------------
    async def send_effect(self, effect: Effect) -> EffectReceipt:
        """发送回合内 effect：只取受理回执，不等待目标回合。"""
        return await self._runtime.deliver_effect(effect, wait=False)

    async def receive_effect(
        self, effect: Effect, *, wait: bool = True
    ) -> EffectReceipt:
        """接收一条效果；每节点串行处理，激活后可等待回合结果。"""
        if not self.enabled and not (
            effect.kind == "cancel"
            and effect.meta.get("runtime_internal") is True
        ):
            return EffectReceipt(effect, False, "target_disabled")
        current = self.current_ticket
        turn_id = current.token.turn_id if current is not None else ""
        if effect.source_id and effect.source_id == effect.target_id:
            await self._events.emit(
                EffectRejected(effect=effect, turn_id=turn_id, reason="self_target")
            )
            return EffectReceipt(effect, False, "self_target")
        async with self._lock:
            before_seq = self._roles.last_seq(self.id)
            try:
                result = await self._apply_effect(effect)
            except Exception:
                log.exception("[%s] effect handler 失败: %s", self.id, effect.kind)
                await self._events.emit(
                    EffectRejected(
                        effect=effect,
                        turn_id=turn_id,
                        reason="handler_error",
                    )
                )
                return EffectReceipt(effect, False, "handler_error")
            if result is None:
                await self._events.emit(
                    EffectRejected(
                        effect=effect,
                        turn_id=turn_id,
                        reason="unknown_kind",
                    )
                )
                return EffectReceipt(effect, False, "unknown_kind")
            after_seq = self._roles.last_seq(self.id)
            observation_seq = after_seq if after_seq > before_seq else 0
            await self._events.emit(
                EffectApplied(
                    effect,
                    activate=result.activate,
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
            if not result.activate:
                return EffectReceipt(effect, True, result.reason)
            future, reason = await self._request_activation(
                effect, observation_seq
            )
        if future is None or not wait:
            return EffectReceipt(effect, True, reason)
        return EffectReceipt(effect, True, reason, await future)

    def record_observation(self, entry: HistoryEntry) -> None:
        """把中立观察写入历史（先记录后排队）；perceive handler 的写入口。"""
        self._roles.record_observation(self.id, entry)

    def update_card(self, updates: dict) -> tuple[str, ...] | None:
        """把白名单卡更新交给角色域门面。"""
        return self._roles.update_card(self.id, updates)

    # -- 激活裁决与暂缓 --------------------------------------------------
    async def _request_activation(
        self, effect: Effect, observation_seq: int
    ) -> tuple[asyncio.Future | None, str]:
        """闸门 → 准入裁决 → 发票或暂缓；返回结果 future 与受理原因。"""
        if not self._roles.has(self.id):
            return None, "missing_role"
        mode = effect.activation or Activation.AUTO
        if mode is Activation.NEVER:
            return None, "record_only"
        if mode is Activation.FORCE:
            decision = Activation.FORCE
        else:
            decision = await self._decide_activation(effect)
        if decision is Activation.NEVER:
            await self._events.emit(
                TurnAdmitted(self.id, effect, False, "gate_rejected")
            )
            return None, "gate_rejected"
        if self.busy:
            # FORCE 跳过忙时策略，直接 required 顶替；AUTO 才询问 replace/defer。
            if decision is not Activation.FORCE:
                busy = await self._decide_busy(effect)
                if busy == "defer":
                    future = asyncio.get_running_loop().create_future()
                    await self._defer(
                        effect,
                        observation_seq,
                        required=False,
                        reason="deferred",
                        future=future,
                    )
                    return future, "deferred"
            return await self._replace(effect, observation_seq)
        await self._clear_pending("superseded")
        future = asyncio.get_running_loop().create_future()
        await self._events.emit(
            TurnAdmitted(self.id, effect, True, "activated")
        )
        self._admit(effect, observation_seq, future)
        return future, "activated"

    async def _replace(
        self, effect: Effect, observation_seq: int
    ) -> tuple[asyncio.Future, str]:
        """取消排队票或提交前 Turn，把新意图转为 settle 后必跑的 pending。

        先递增 generation、标记当前票取消，再存 required pending 后撤票；换票
        期间暂停 pending 放行，避免旧票结算与新意图发票互相穿插形成孤儿。
        """
        self._replacing = True
        try:
            await self._clear_pending("superseded")
            self.bump_generation()
            self._mark_ticket_cancelled("replaced")
            future = asyncio.get_running_loop().create_future()
            # 先存 pending 再撤票，避免旧票结算时新意图成为无人放行的孤儿。
            await self._defer(
                effect,
                observation_seq,
                required=True,
                reason="replace",
                future=future,
            )
            if self._active_turn is not None:
                outcome = self._active_turn.cancel("replaced")
                if outcome == "too_late":
                    await self._events.emit(
                        CancelTooLate(
                            self.id,
                            self._active_turn.token.turn_id,
                            "postcommit",
                        )
                    )
            for ticket_id in self._scheduler.cancel_queued(self.id):
                await self._events.emit(
                    TicketCanceled(self.id, ticket_id, "replaced")
                )
            await self._events.emit(
                TurnAdmitted(self.id, effect, True, "replace_pending")
            )
        finally:
            self._replacing = False
            if not self.busy:
                await self._release_pending()
        return future, "replace_pending"

    async def _defer(
        self,
        effect: Effect,
        observation_seq: int,
        *,
        required: bool,
        reason: str,
        future: asyncio.Future | None = None,
    ) -> None:
        """把一个激活意图放入唯一 pending 槽；新意图覆盖旧意图。"""
        await self._clear_pending("superseded")
        self._pending = PendingActivation(
            trigger=effect,
            intent_kind=self._intent_kind_for(effect),
            meta=dict(effect.meta),
            observation_seq=observation_seq,
            required=required,
            reason=reason,
            future=future,
        )
        await self._events.emit(
            ActivationDeferred(self.id, effect, reason, required)
        )

    async def _clear_pending(self, reason: str) -> None:
        """丢弃当前 pending，并以 None 结束其调用方回执。"""
        pending = self._pending
        if pending is None:
            return
        self._pending = None
        if pending.future is not None and not pending.future.done():
            pending.future.set_result(None)
        await self._events.emit(
            ActivationDropped(self.id, pending.trigger, reason)
        )

    # -- 发票与结算 ------------------------------------------------------
    def _admit(
        self,
        effect: Effect,
        observation_seq: int,
        future: asyncio.Future | None,
        *,
        enqueued_at: float | None = None,
    ) -> AdmissionTicket:
        """发放取餐票并提交给调度器；调用方等待叫号后的结果。"""
        self.bump_generation()
        token = self._runtime.new_turn_token(self.id, self.generation)
        ticket = AdmissionTicket(
            role_id=self.id,
            intent_kind=self._intent_kind_for(effect),
            token=token,
            trigger=effect,
            meta=dict(effect.meta),
            enqueued_at=(
                enqueued_at if enqueued_at is not None else time.monotonic()
            ),
        )
        self._ticket = ticket
        task = asyncio.create_task(self._execute(ticket, future))
        self._ticket_tasks.add(task)
        task.add_done_callback(self._ticket_tasks.discard)
        return ticket

    async def _execute(
        self, ticket: AdmissionTicket, future: asyncio.Future | None
    ) -> None:
        """等待叫号并把 Turn 结果写回回执；settle 后结算 pending。

        _admit 到 scheduler.schedule 之间存在取消窗口，若票已标记取消则跳过入队，
        发 TicketCanceled 并以 None 落地回执；wait_idle 等待本任务，不能只查队列。
        """
        result: TurnResult | None = None
        cancel_reason = self._cancelled_tickets.pop(ticket.ticket_id, None)
        if cancel_reason is not None:
            await self._events.emit(
                TicketCanceled(self.id, ticket.ticket_id, cancel_reason)
            )
            current = self._ticket is ticket
            if current:
                self._ticket = None
            if future is not None and not future.done():
                future.set_result(None)
            if current and not self._replacing:
                await self._release_pending()
            return
        try:
            result = await self._scheduler.schedule(
                ticket, executor=self._run_ticket
            )
        except Exception:
            log.exception("[%s] 取餐票执行失败", self.id)
        finally:
            self._cancelled_tickets.pop(ticket.ticket_id, None)
            current = self._ticket is ticket
            if current:
                self._ticket = None
            if future is not None and not future.done():
                future.set_result(result)
            if current and not self._replacing:
                await self._release_pending()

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

    async def _release_pending(self) -> None:
        """settle 后结算 pending：已被本回合看到的可选意图直接合并掉。

        普通 defer 按 observation_seq≤knowledge_upto 合并；required 顶替必须跑。
        释放时保留原 enqueued_at 供 aging 使用，关闭或角色不存在则让回执落地为 None。
        """
        pending = self._pending
        if pending is None:
            return
        self._pending = None
        if (
            not pending.required
            and pending.observation_seq > 0
            and pending.observation_seq <= self._knowledge_upto
        ):
            await self._events.emit(
                ActivationMerged(
                    self.id, pending.trigger, "knowledge_seen"
                )
            )
            if pending.future is not None and not pending.future.done():
                pending.future.set_result(None)
            return
        if not self.enabled or not self._roles.has(self.id):
            if pending.future is not None and not pending.future.done():
                pending.future.set_result(None)
            return
        self._admit(
            pending.trigger,
            pending.observation_seq,
            pending.future,
            enqueued_at=pending.enqueued_at,
        )

    # -- 取消与关闭 ------------------------------------------------------
    def _mark_ticket_cancelled(self, reason: str) -> None:
        """标记当前取餐票，覆盖发票后尚未进入调度器的取消窗口。"""
        if self._ticket is not None:
            self._cancelled_tickets[self._ticket.ticket_id] = reason

    async def cancel(self, reason: str = "canceled") -> list[str]:
        """取消 pending、排队票与提交前 Turn；返回被取消的票号。"""
        self.bump_generation()
        self._mark_ticket_cancelled(reason)
        await self._clear_pending(reason)
        canceled = self._scheduler.cancel_queued(self.id)
        for ticket_id in canceled:
            await self._events.emit(
                TicketCanceled(self.id, ticket_id, reason)
            )
        turn = self._active_turn
        if turn is not None:
            outcome = turn.cancel(reason)
            if outcome == "too_late":
                await self._events.emit(
                    CancelTooLate(self.id, turn.token.turn_id, reason)
                )
        return canceled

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
                    "intent_kind": self._pending.intent_kind,
                    "required": self._pending.required,
                    "observation_seq": self._pending.observation_seq,
                    "reason": self._pending.reason,
                }
                if self._pending is not None
                else None
            ),
            "knowledge_upto": self._knowledge_upto,
        }
