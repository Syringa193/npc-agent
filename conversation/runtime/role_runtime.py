"""角色的动态运行时：单槽位、顶替与 effect 唯一入口。

每个节点只有一个请求槽位（idle / queued / running）。所有改变节点的请求
都以 Effect 到达 `receive_effect`，由注册的 handler 执行；每节点 intake
串行（asyncio.Lock），保证并发效果 last-wins 且槽位不被破坏。

核心完整性的落点：
- 先记录后排队：perceive handler 先写观察入历史，再评估激活；
- generation：每次顶替递增，提交前校验，过期结果绝不提交；
- 单槽位顶替：取消运行中/丢弃排队中，新请求入队尾；
- 回执落地：被顶替/取消的请求 future 以 None 结束，不悬空。
"""

from __future__ import annotations

import asyncio
import logging
from enum import Enum
from typing import TYPE_CHECKING

from conversation.types import (
    INITIATE,
    ActivationContext,
    Effect,
    EffectReceipt,
    EffectRegistry,
    EffectResult,
    HistoryEntry,
    InitiateContext,
    ReplaceContext,
    TurnAbortedError,
    TurnPhase,
    TurnRequest,
    TurnResult,
)
from conversation.runtime.turn import TurnRunner, TurnState
from conversation.events import EventStream
from conversation.turn_events import (
    EffectApplied,
    EffectRejected,
    HistoryCommitted,
    ObservationRecorded,
    TurnAborted,
    TurnAdmitted,
    TurnCanceled,
)

if TYPE_CHECKING:
    from conversation.plugins.policy_chains import (
        GateChain,
        PrecommitChain,
        ReplacePolicyChain,
    )
    from conversation.runtime import ConversationRuntime

log = logging.getLogger(__name__)


class SlotState(Enum):
    """节点槽位的只读投影：空闲 / 排队 / 运行。"""

    IDLE = "idle"
    QUEUED = "queued"
    RUNNING = "running"


class RoleRuntime:
    """节点动态外壳：单槽位、顶替策略、generation 与 effect 入口。"""

    def __init__(
        self,
        role_id: str,
        *,
        roles,
        runtime: "ConversationRuntime",
        events: EventStream,
        activation_gate: "GateChain",
        initiate_gate: "GateChain",
        replace_policy: "ReplacePolicyChain",
        precommit_policy: "PrecommitChain",
        effect_registry: EffectRegistry,
        enabled: bool = True,
    ) -> None:
        """建立节点运行时并保存其闸门、策略与事件依赖。"""
        self.id = role_id
        self.enabled = enabled
        self.generation = 0
        self._roles = roles
        self._runtime = runtime
        self._scheduler = runtime.scheduler
        self._events = events
        self._activation_gate = activation_gate
        self._initiate_gate = initiate_gate
        self._replace_policy = replace_policy
        self._precommit_policy = precommit_policy
        self._effects = effect_registry
        self._lock = asyncio.Lock()
        self._queued_request: TurnRequest | None = None
        self._active_request: TurnRequest | None = None
        self._pending: asyncio.Task | None = None
        self._inner_task: asyncio.Task | None = None
        self.turn_state = TurnState()
        self._runner = self._create_turn_runner()

    # -- 依赖 ------------------------------------------------------------
    @property
    def runtime(self) -> "ConversationRuntime":
        """所属对话层 runtime 门面。"""
        return self._runtime

    @property
    def events(self) -> EventStream:
        """事件流。"""
        return self._events

    @property
    def role(self):
        """当前角色门面；角色已关闭时返回 None。

        effect handler 在 receive_effect 的串行上下文里可通过它调用 Role 公共写
        方法；普通插件读取角色请用 RoleView 投影。
        """
        return self._roles.get(self.id)

    # -- 槽位与回合态 ----------------------------------------------------
    @property
    def busy(self) -> bool:
        """是否持有槽位（queued 或 running）。"""
        return self.turn_state.current_token is not None or self._queued_request is not None

    @property
    def slot_state(self) -> SlotState:
        """槽位只读投影。"""
        if self.turn_state.current_token is not None:
            return SlotState.RUNNING
        if self._queued_request is not None:
            return SlotState.QUEUED
        return SlotState.IDLE

    @property
    def phase(self) -> TurnPhase:
        """当前回合相位。"""
        return self.turn_state.phase

    @property
    def current_token(self):
        """当前回合令牌。"""
        return self.turn_state.current_token

    @property
    def current_request(self) -> TurnRequest | None:
        """当前排队或运行中的请求；空闲时为 None。"""
        return self._active_request or self._queued_request

    def bump_generation(self) -> int:
        """递增并返回本节点的回合版本（顶替时调用）。"""
        self.generation += 1
        return self.generation

    def advance_phase(self, phase: TurnPhase) -> None:
        """推进本回合的观测相位。"""
        self.turn_state.advance_phase(phase)

    def raise_if_aborted(self) -> None:
        """若回合已中止则抛出异常。"""
        self.turn_state.raise_if_aborted()

    def raise_if_token_invalid(self, token) -> None:
        """若令牌已被新激活取代则抛出异常。"""
        self.turn_state.raise_if_token_invalid(token, self.generation)

    # -- 可继承的骨架 ----------------------------------------------------
    def _create_turn_runner(self) -> TurnRunner:
        """创建回合执行器；扩展可替换提交/交付顺序。"""
        return TurnRunner(self)

    async def _apply_effect(self, effect: Effect) -> EffectResult | None:
        """异步分发 effect 到 handler；扩展可覆盖注册表或增加分支。"""
        return await self._effects.apply(self, effect)

    def _intent_kind_for(self, effect: Effect) -> str:
        """返回效果携带的显式回合意图。"""
        return effect.intent

    def _trigger_for(self, effect: Effect) -> dict:
        """返回效果携带的开放触发载荷。"""
        return effect.data

    async def _decide_activation(self, effect: Effect) -> bool:
        """激活裁决；默认走 S1/S2 闸门链。"""
        role = self._roles.view(self.id)
        current = self.current_request
        turn_id = current.token.turn_id if current is not None else ""
        intent_kind = self._intent_kind_for(effect)
        if effect.intent == INITIATE:
            return await self._initiate_gate.gate(
                InitiateContext(
                    self.id,
                    str(effect.data.get("goal", "")),
                    role,
                    effect,
                    intent_kind,
                )
            )
        return await self._activation_gate.gate(
            ActivationContext(
                self.id,
                effect,
                role,
                turn_id,
                intent_kind,
                current,
            )
        )

    async def _decide_busy(self, effect: Effect) -> str:
        """忙时策略；默认走 S10 链，返回 replace/defer。"""
        current = self.current_request
        return await self._replace_policy.decide(
            ReplaceContext(
                self.id,
                self.slot_state.value,
                effect,
                self._roles.view(self.id),
                current.token.turn_id if current is not None else "",
                self._intent_kind_for(effect),
                current,
            )
        )

    async def _after_commit(self, event: HistoryCommitted) -> None:
        """提交后的扩展钩子；默认不做任何事。"""
        return None

    # -- effect 唯一入口 -------------------------------------------------
    async def receive_effect(self, effect: Effect) -> EffectReceipt:
        """接收一条效果；每节点串行处理，激活后等待回合结果。"""
        if not self.enabled:
            return EffectReceipt(effect, False, "target_disabled")
        async with self._lock:
            try:
                result = await self._apply_effect(effect)
            except Exception:
                log.exception("[%s] effect handler 失败: %s", self.id, effect.kind)
                await self._events.emit(
                    EffectRejected(effect, "handler_error")
                )
                return EffectReceipt(effect, False, "handler_error")
            if result is None:
                await self._events.emit(
                    EffectRejected(effect, "unknown_kind")
                )
                return EffectReceipt(effect, False, "unknown_kind")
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
                    )
                )
            elif effect.kind == "cancel":
                for turn_id in result.detail:
                    await self._events.emit(
                        TurnCanceled(self.id, turn_id, "canceled")
                    )
            if not result.activate:
                return EffectReceipt(effect, True, result.reason)
            future, reason = await self._request_activation(effect)
        if future is None:
            return EffectReceipt(effect, True, reason)
        return EffectReceipt(effect, True, reason, await future)

    async def _request_activation(
        self, effect: Effect
    ) -> tuple[asyncio.Future | None, str]:
        """闸门 → 忙时策略 → 顶替 → 入队；返回结果 future 与受理原因。"""
        role = self.role
        if role is None:
            return None, "missing_role"
        if not await self._decide_activation(effect):
            await self._events.emit(
                TurnAdmitted(self.id, effect, False, "gate_rejected")
            )
            return None, "gate_rejected"
        if self.busy:
            decision = await self._decide_busy(effect)
            if decision == "defer":
                await self._events.emit(
                    TurnAdmitted(self.id, effect, False, "deferred")
                )
                return None, "deferred"
            self.bump_generation()
            if self.turn_state.current_token is not None and self.turn_state.precommit():
                self._cancel_running()
            for turn_id in self._scheduler.cancel_queued(self.id):
                await self._events.emit(
                    TurnCanceled(self.id, turn_id, "replaced")
                )
            self._queued_request = None
        else:
            self.bump_generation()
        await self._events.emit(
            TurnAdmitted(self.id, effect, True, "activated")
        )
        token = self._runtime.new_turn_token(self.id, self.generation)
        request = TurnRequest(
            role_id=self.id,
            intent_kind=self._intent_kind_for(effect),
            token=token,
            trigger=effect,
            meta=dict(effect.meta),
        )
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self._queued_request = request
        task = asyncio.create_task(self._execute(request, future))
        self._pending = task
        task.add_done_callback(self._clear_pending)
        return future, "activated"

    def _clear_pending(self, task: asyncio.Task) -> None:
        """清掉已完成的排队任务引用。"""
        if self._pending is task:
            self._pending = None

    async def _execute(
        self, request: TurnRequest, future: asyncio.Future
    ) -> None:
        """等调度许可执行回合，并把结果写回回执 future。"""
        result: TurnResult | None = None
        try:
            result = await self._scheduler.schedule(
                request, executor=self.run
            )
        finally:
            if self._queued_request is request:
                self._queued_request = None
            if not future.done():
                future.set_result(result)

    # -- 回合执行 --------------------------------------------------------
    async def run(self, request: TurnRequest) -> TurnResult | None:
        """执行一个已获许可的回合（scheduler 的 executor）。"""
        self._queued_request = None
        self._active_request = request
        self.turn_state.current_token = request.token
        self.turn_state.current_task = asyncio.current_task()
        self.turn_state.reset_abort()
        self.turn_state.advance_phase(TurnPhase.BUILDING_CONTEXT)
        inner = asyncio.create_task(self._runner.execute(request))
        self._inner_task = inner
        try:
            return await inner
        except asyncio.CancelledError:
            if inner.cancelled():
                await self._emit_aborted(request, "canceled")
                return None
            inner.cancel()
            raise
        except TurnAbortedError as exc:
            await self._emit_aborted(request, exc.reason, exc.phase)
            return None
        finally:
            if self._active_request is request:
                self._active_request = None
            self.turn_state.current_token = None
            self.turn_state.current_task = None
            self._inner_task = None
            if self.turn_state.phase not in (TurnPhase.COMPLETED, TurnPhase.ABORTED):
                self.turn_state.advance_phase(TurnPhase.ABORTED)

    async def _emit_aborted(
        self, request: TurnRequest, reason: str, phase: TurnPhase | None = None
    ) -> None:
        """发出回合中止事实。"""
        await self._events.emit(
            TurnAborted(
                self.id,
                phase or self.turn_state.phase,
                turn_id=request.token.turn_id,
                reason=reason,
            )
        )

    # -- 取消 ------------------------------------------------------------
    def cancel(self, reason: str = "canceled") -> list[str]:
        """取消在途（提交前）与排队回合；返回被取消的排队 turn_id。"""
        self.bump_generation()
        self.turn_state.request_abort(reason)
        self._cancel_running()
        canceled = self._scheduler.cancel_queued(self.id)
        if self._queued_request is not None:
            self._queued_request = None
        return canceled

    def _cancel_running(self) -> None:
        """硬取消在途回合；提交点之后不取消（只能补偿）。"""
        inner = self._inner_task
        if (
            inner is not None
            and not inner.done()
            and self.turn_state.precommit()
        ):
            inner.cancel()

    # -- 记录 ------------------------------------------------------------
    def record_observation(self, entry: HistoryEntry) -> None:
        """把中立观察写入历史（先记录后排队）。"""
        role = self.role
        if role is not None:
            role.record_observation(entry)

    # -- 观测 ------------------------------------------------------------
    async def _wait_running(self) -> None:
        """等待当前正在执行的回合结束；不等待被持留的排队请求。"""
        while True:
            inner = self._inner_task
            if inner is not None and not inner.done():
                await asyncio.gather(inner, return_exceptions=True)
                continue
            if self.turn_state.current_token is None:
                return
            await asyncio.sleep(0)

    async def wait_idle(self) -> None:
        """等待节点的排队任务、当前回合与回执全部落地。"""
        while True:
            pending = [
                task
                for task in (self._pending, self._inner_task)
                if task is not None and not task.done()
            ]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
                continue
            if not self.busy:
                return
            await asyncio.sleep(0)

    def snapshot(self) -> dict:
        """返回基础数据与回合态的合并快照。"""
        return {
            "role_id": self.id,
            "enabled": self.enabled,
            "generation": self.generation,
            **self.turn_state.snapshot(),
            "slot_state": self.slot_state.value,
            "queued_turn_id": (
                self._queued_request.token.turn_id
                if self._queued_request is not None
                else ""
            ),
        }
