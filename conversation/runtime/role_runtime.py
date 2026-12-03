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
import copy
import logging
import time
from typing import TYPE_CHECKING, Any

from conversation.effects import EffectRegistry
from conversation.role.types import (
    HistoryEntry,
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
    AdmissionTicket,
    Effect,
    EffectReceipt,
    EffectResult,
    EventStream,
    PendingActivation,
    SlotState,
    TurnResult,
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
        self._replacing = False
        self._active_turn: Turn | None = None
        self._last_turn: Turn | None = None
        self._deferred_card_updates: list[dict[str, Any]] = []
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
        self, effect: Effect
    ) -> ActivationDecision:
        """把触发上下文交给角色激活入口，由 activation 完成裁决。"""
        current = self.current_ticket
        return await self._activation.decide(
            ActivationContext(
                role_id=self.id,
                turn_id=current.token.turn_id if current is not None else "",
                trigger=effect,
                role=self._roles.view(self.id),
                current_ticket=current,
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

    def record_observation(self, entry: HistoryEntry) -> None:
        """把中立观察写入历史（先记录后排队）；perceive handler 的写入口。"""
        if self._roles.has(self.id):
            self._roles.apply(self.id, RolePatch.history_append(entry))

    def update_card(self, updates: dict) -> tuple[str, ...] | None:
        """把 effect/管理性卡映射交给角色域字段级写入口。

        活跃 Turn 期间只登记待提交的卡更新，等 Turn settle 后再应用；关闭中的
        节点拒绝更新。观察仍由 `record_observation` 立即写入，Turn 内 view 的
        card/config 是稳定快照。
        """
        if not self.enabled or not self._roles.has(self.id):
            return None
        allowed = RoleCard.CONTENT_FIELDS + ("configs",)
        accepted = tuple(key for key in updates if key in allowed)
        patch = RolePatch.from_card_mapping(updates)
        if not patch.updates:
            return ()
        if self._active_turn is not None:
            self._deferred_card_updates.append(copy.deepcopy(updates))
            return accepted
        self._roles.apply(self.id, patch)
        return accepted

    # -- 激活裁决与暂缓 --------------------------------------------------
    async def _request_activation(
        self, effect: Effect, observation_seq: int
    ) -> tuple[asyncio.Future | None, str]:
        """闸门 → 准入裁决 → 发票或暂缓；返回结果 future 与受理原因。"""
        if not self._roles.has(self.id):
            return None, "missing_role"
        if effect.activation is Activation.NEVER:
            return None, "record_only"
        if effect.activation is Activation.FORCE:
            decision = ActivationDecision(True, replace=True, reason="forced")
        else:
            decision = await self._decide_activation(effect)
        self.runtime._append_record(
            "turn_admitted",
            {
                "role_id": self.id,
                "admitted": decision.activate,
                "replace": decision.replace,
                "reason": decision.reason or effect.reason,
            },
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
        if self.busy:
            # replace=True 直接顶替；否则暂缓为可选 pending。
            if not decision.replace:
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
            TurnAdmitted(
                self.id,
                effect,
                True,
                decision.reason or "activated",
            )
        )
        self._admit(effect, observation_seq, future)
        return future, "activated"

    async def _replace(
        self, effect: Effect, observation_seq: int
    ) -> tuple[asyncio.Future, str]:
        """把新意图转为 settle 后必跑的 pending，旧 Turn 先完成收尾。

        有活跃 Turn 时不再立即失效或取消它：旧 Turn 用原 token 完成提交/交付，
        新意图作为 required pending 等 settle 后出票。只有没有活跃 Turn 时，
        才撤掉尚未入队的票并递增 generation。这样已完成的结果不会被顶替意图
        丢弃，也不会与新 Turn 并发写角色状态。
        """
        self._replacing = True
        try:
            await self._clear_pending("superseded")
            future = asyncio.get_running_loop().create_future()
            # 先存 pending 再撤票，避免旧票结算时新意图成为无人放行的孤儿。
            await self._defer(
                effect,
                observation_seq,
                required=True,
                reason="replace",
                future=future,
            )
            if self._active_turn is None:
                self.bump_generation()
                self._mark_ticket_cancelled("replaced")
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
            token=token,
            trigger=effect,
            observation_seq=observation_seq,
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
        cancel_reason = self._cancelled_tickets.get(ticket.ticket_id)
        if cancel_reason is not None:
            await self._events.emit(
                TicketCanceled(self.id, ticket.ticket_id, cancel_reason)
            )
            await self._finish_ticket(ticket, future, None)
            return
        result: TurnResult | None = None
        try:
            result = await self._scheduler.schedule(
                ticket, executor=self._run_ticket
            )
        except Exception:
            log.exception("[%s] 取餐票执行失败", self.id)
        finally:
            await self._finish_ticket(ticket, future, result)

    async def _finish_ticket(
        self,
        ticket: AdmissionTicket,
        future: asyncio.Future | None,
        result: TurnResult | None,
    ) -> None:
        """清理当前票并落定回执；仅当票仍属本节点时放行 pending。"""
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
            self._flush_deferred_card_updates()

    def _flush_deferred_card_updates(self) -> None:
        """在 Turn settle 后按到达顺序应用暂缓的卡/配置更新。"""
        pending = self._deferred_card_updates
        if not pending:
            return
        self._deferred_card_updates = []
        if not self._roles.has(self.id):
            return
        for updates in pending:
            patch = RolePatch.from_card_mapping(updates)
            if not patch.updates:
                continue
            try:
                self._roles.apply(self.id, patch)
            except Exception:
                log.exception("[%s] 暂缓卡更新提交失败", self.id)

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
        for ticket_id in self._scheduler.cancel_queued(self.id):
            await self._events.emit(
                TicketCanceled(self.id, ticket_id, reason)
            )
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
