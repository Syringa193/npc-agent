"""一个已获调度许可的回合执行器：思考 → 提交 → 交付。

RoleRuntime 负责激活、准入、排队与原地重载；TurnRunner 只负责“这一回合怎么
跑完”：申请 LLM 槽、驱动 RoleAgent、写历史、投递效果、传播话语、发输出
消息、记录指标。它不重新请求调度器，也不决定节点状态转换的入口。
"""

from __future__ import annotations

import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from npc_agent.conversation.plugins.types import StepPhase
from npc_agent.shared.internal_effect import InternalEffect
from npc_agent.shared.response import RoleResponse
from npc_agent.shared.turn import (
    HistoryCommitted,
    TurnCompleted,
    TurnMetrics,
    TurnPhase,
    TurnResult,
    TurnToken,
)

if TYPE_CHECKING:
    from npc_agent.conversation.runtime.role_runtime import RoleRuntime
    from npc_agent.conversation.scheduler.request import TurnRequest


class TurnRunner:
    def __init__(self, role_runtime: "RoleRuntime") -> None:
        self._role_runtime = role_runtime

    async def execute(self, request: "TurnRequest") -> TurnResult | None:
        role_runtime = self._role_runtime
        role = role_runtime.role
        if role is None:
            return None
        intent = request.intent
        token = request.token
        llm_wait_start = time.perf_counter()
        async with role_runtime.scheduler.llm_slot():
            llm_wait_ms = round((time.perf_counter() - llm_wait_start) * 1000, 2)
            role_runtime.raise_if_token_invalid(token)
            outcome = await role.run_turn(
                intent,
                token,
                role_runtime,
                on_admitted=lambda: role_runtime.scheduler.note_turn(role_runtime.id),
            )

        metrics = dict(outcome.metrics)
        metrics["llm_wait_ms"] = llm_wait_ms

        role_runtime.runtime.step.begin(StepPhase.COMMIT)
        role_runtime.phase = TurnPhase.DISPATCHING
        dispatch_start = time.perf_counter()
        role.commit_turn(intent, outcome.response)
        await role_runtime.events.emit(
            HistoryCommitted(role_runtime.id, token.turn_id, outcome.spoke)
        )
        effects = await self._deliver_effects(role, outcome.response, token)
        if outcome.response.say:
            await self._propagate_speech(role, outcome.response.say, token)
        result = TurnResult(
            role_id=role_runtime.id,
            response=outcome.response,
            executed=[],
            blocks=outcome.blocks,
            intent=intent,
            spoke=outcome.spoke,
            metrics={**metrics, "effect_count": len(effects)},
            turn_id=token.turn_id,
            turn_seq=token.turn_seq,
            effects=effects,
        )
        await self._send_output(role, outcome.response, token, result)
        role.save()
        metrics["dispatch_ms"] = round(
            (time.perf_counter() - dispatch_start) * 1000, 2
        )
        metrics["total_ms"] = round(
            metrics.get("context_ms", 0.0)
            + metrics.get("llm_wait_ms", 0.0)
            + metrics.get("llm_ms", 0.0)
            + metrics["dispatch_ms"],
            2,
        )
        result.metrics = {**metrics, "effect_count": len(effects)}
        role_runtime.phase = TurnPhase.COMPLETED
        role_runtime.reset_abort()
        role_runtime.finish_turn()
        await self._emit_metrics(intent, token, metrics, outcome.spoke)
        return result

    async def _emit_metrics(
        self, intent: Any, token: TurnToken, metrics: dict, spoke: bool
    ) -> None:
        role_runtime = self._role_runtime
        await role_runtime.events.emit(
            TurnMetrics(
                role_id=role_runtime.id,
                intent_kind=intent.kind,
                timings_ms=metrics,
                prompt_chars=metrics.get("prompt_chars", 0),
                block_count=metrics.get("block_count", 0),
                usage=metrics.get("usage", {}),
                spoke=spoke,
                turn_id=token.turn_id,
            )
        )

    async def _deliver_effects(
        self, role: Any, response: RoleResponse, token: TurnToken
    ) -> list[InternalEffect]:
        role_runtime = self._role_runtime
        applied: list[InternalEffect] = []
        for proposed in response.effects:
            effect = replace(proposed, source_id=role.id)
            applied.extend(
                await role_runtime.runtime.deliver_effect(role.id, effect, token)
            )
        return applied

    async def _propagate_speech(
        self, role: Any, text: str, token: TurnToken
    ) -> None:
        role_runtime = self._role_runtime
        await role_runtime.runtime.propagate_speech(role.id, text, token)

    async def _send_output(
        self, role: Any, response: RoleResponse, token: TurnToken, result: TurnResult
    ) -> None:
        role_runtime = self._role_runtime
        await role_runtime.runtime.emit_output(role.id, response, token, result)
