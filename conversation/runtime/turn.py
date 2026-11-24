"""一个已获调度许可的回合执行器：思考 → 提交 → 交付。

RoleRuntime 负责激活、顶替与排队；TurnRunner 只负责“这一回合怎么跑完”：
驱动 RoleAgent、原子提交（校验 generation）、发提交事实、投递响应声明的
effects、交付输出、记录指标。它不重新请求调度器，也不决定节点状态转换。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from conversation.runtime.output import TurnOutput
from conversation.types import (
    PreparedTurn,
    TurnAbortedError,
    TurnPhase,
    TurnRequest,
    TurnResult,
    TurnToken,
)
from conversation.turn_events import CompensationNeeded, HistoryCommitted, TurnMetrics

if TYPE_CHECKING:
    from conversation.role.types import AgentTurnOutcome
    from conversation.runtime.role_runtime import RoleRuntime

log = logging.getLogger(__name__)


@dataclass
class TurnState:
    """角色节点的回合执行态：phase、令牌、任务与中止标志。"""

    phase: TurnPhase = TurnPhase.IDLE
    current_token: TurnToken | None = None
    current_task: asyncio.Task | None = None
    abort_requested: bool = False
    abort_reason: str = "aborted"

    def advance_phase(self, phase: TurnPhase) -> None:
        """推进本回合的观测相位。"""
        self.phase = phase

    def precommit(self) -> bool:
        """当前回合是否仍在提交点之前。"""
        return self.current_token is not None and self.phase not in (
            TurnPhase.DISPATCHING,
            TurnPhase.COMPLETED,
        )

    def request_abort(self, reason: str = "aborted") -> None:
        """记录中止请求与原因。"""
        self.abort_requested = True
        self.abort_reason = reason

    def reset_abort(self) -> None:
        """清除中止请求。"""
        self.abort_requested = False
        self.abort_reason = "aborted"

    def raise_if_aborted(self) -> None:
        """若存在中止请求则抛出异常，并消费该请求。"""
        if self.abort_requested:
            reason = self.abort_reason
            self.reset_abort()
            raise TurnAbortedError(
                "角色节点的回合被中止", reason=reason, phase=self.phase
            )

    def raise_if_token_invalid(self, token: TurnToken, generation: int) -> None:
        """令牌被更新或回合已中止时抛出异常。"""
        if token.generation != generation:
            raise TurnAbortedError(
                "角色节点的回合已被更新的触发取代",
                reason="superseded",
                phase=self.phase,
            )
        self.raise_if_aborted()

    def snapshot(self) -> dict:
        """返回回合态的可观测快照。"""
        return {
            "phase": self.phase.value,
            "turn_id": (
                self.current_token.turn_id if self.current_token is not None else ""
            ),
            "abort_requested": self.abort_requested,
        }


class TurnRunner:
    """已获许可回合的执行器：驱动 RoleAgent 完成提交、交付与观测。"""

    def __init__(self, role_runtime: "RoleRuntime") -> None:
        """绑定所属角色运行时。"""
        self._role_runtime = role_runtime

    async def execute(self, request: "TurnRequest") -> TurnResult | None:
        """执行一个回合；扩展覆盖 `_execute` 改写提交/交付顺序。"""
        return await self._execute(request)

    async def _execute(self, request: "TurnRequest") -> TurnResult | None:
        """执行一个回合，完成原子提交、效果投递与输出交付。"""
        node = self._role_runtime
        role = node.role
        if role is None:
            raise TurnAbortedError("角色不存在", reason="missing_role")
        token = request.token
        trigger = node._trigger_for(request.trigger)
        node.raise_if_token_invalid(token)

        turn_start = time.perf_counter()
        outcome = await role.run_turn(
            request.intent_kind, trigger, token, node
        )
        try:
            node.raise_if_token_invalid(token)
        except TurnAbortedError:
            await self._compensate_side_effects(
                node, token, outcome, "superseded_before_commit"
            )
            raise

        prepared = PreparedTurn(
            role_id=node.id,
            token=token,
            intent_kind=request.intent_kind,
            request=request,
            response=outcome.response,
            blocks=tuple(outcome.blocks),
            metrics=dict(outcome.metrics),
            side_effects=tuple(outcome.side_effects),
        )
        prepared = await node._precommit_policy.review(prepared)
        if prepared is None:
            await self._compensate_side_effects(
                node, token, outcome, "precommit_rejected"
            )
            raise TurnAbortedError(
                "提交前策略拒绝回合", reason="precommit_rejected", phase=TurnPhase.READY
            )
        try:
            node.raise_if_token_invalid(token)
        except TurnAbortedError:
            await self._compensate_side_effects(
                node, token, outcome, "superseded_during_precommit"
            )
            raise
        response = prepared.response
        spoke = bool(response.say)

        # 提交点（原子）：校验 generation → 写历史 → 标记 → 交输出。
        node.turn_state.advance_phase(TurnPhase.DISPATCHING)
        role.commit_turn(prepared.intent_kind, response)
        committed = HistoryCommitted(
            node.id,
            token.turn_id,
            spoke,
            response,
            request.meta,
        )
        await node.events.emit(committed)
        try:
            await node._after_commit(committed)
        except Exception:
            log.exception("[%s] after_commit 扩展钩子失败（已隔离）", node.id)

        delivered = []
        dropped = 0
        for proposed in response.effects:
            effect = replace(
                proposed,
                source_id=node.id,
                meta={
                    **proposed.meta,
                    "origin_turn_id": token.turn_id,
                },
            )
            receipt = await node.runtime.deliver_effect(effect)
            if receipt.accepted:
                delivered.append(effect)
            else:
                dropped += 1

        metrics = dict(prepared.metrics)
        metrics["effect_count"] = len(delivered)
        metrics["effect_attempted"] = len(response.effects)
        metrics["effect_dropped"] = dropped
        result = TurnResult(
            role_id=node.id,
            response=response,
            executed=[],
            blocks=list(prepared.blocks),
            intent_kind=prepared.intent_kind,
            spoke=spoke,
            metrics=metrics,
            turn_id=token.turn_id,
            turn_seq=token.turn_seq,
            effects=delivered,
        )
        await node.runtime._output_gateway.dispatch(
            TurnOutput(token, result)
        )
        role.save()
        metrics["total_ms"] = round(
            (time.perf_counter() - turn_start) * 1000, 2
        )
        result.metrics = metrics
        node.turn_state.advance_phase(TurnPhase.COMPLETED)
        node.turn_state.reset_abort()
        await node.events.emit(
            TurnMetrics(
                role_id=node.id,
                intent_kind=prepared.intent_kind,
                timings_ms=metrics,
                prompt_chars=metrics.get("prompt_chars", 0),
                block_count=metrics.get("block_count", 0),
                usage=metrics.get("usage", {}),
                spoke=spoke,
                turn_id=token.turn_id,
            )
        )
        return result

    async def _compensate_side_effects(
        self, node: "RoleRuntime", token: TurnToken, outcome: "AgentTurnOutcome", reason: str
    ) -> None:
        """回合未提交但已发生工具副作用时发出补偿事实。"""
        if not outcome.side_effects:
            return
        await node.events.emit(
            CompensationNeeded(
                node.id,
                "tool_side_effect",
                token.turn_id,
                reason,
                {
                    "tools": [call.name for call in outcome.side_effects],
                    "count": len(outcome.side_effects),
                },
            )
        )
