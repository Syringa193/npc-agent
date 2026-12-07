"""宿主侧动作恢复：把启动对账发现的未落地动作交给游戏重放或标记补偿。

核心只提供 intent/outcome 事实与 resolve 入口；是否重放、如何补偿由宿主决定。
本模块不 import runtime 实现，只依赖 Pipeline 公开方法与恢复报告类型。
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from conversation.types import IncompleteAction


@dataclass(frozen=True)
class ActionRecoveryResult:
    """一条动作恢复的处理结果。"""

    action_id: str
    decision: str
    ok: bool
    reason: str = ""


ActionDecision = Callable[[IncompleteAction], str]
ActionReplay = Callable[
    [IncompleteAction], tuple[bool, str] | Awaitable[tuple[bool, str]]
]


class ActionRecoveryCoordinator:
    """按策略处理 recovery_report.actions，并登记处理结果。

    默认策略：提供 replay 回调时重放，否则标记 interrupted。策略返回
    "ignore" 时保留在 outbox，等待后续人工处理。
    """

    def __init__(
        self,
        pipeline,
        *,
        replay: ActionReplay | None = None,
        policy: ActionDecision | None = None,
    ) -> None:
        """绑定管线、可选重放器与策略。"""
        self._pipeline = pipeline
        self._replay = replay
        self._policy = policy

    async def reconcile(self) -> list[ActionRecoveryResult]:
        """处理启动报告中的全部未落地动作。"""
        results: list[ActionRecoveryResult] = []
        for action in tuple(self._pipeline.recovery_report.actions):
            decision = self._decide(action)
            if decision == "ignore":
                continue
            ok = False
            reason = decision or "interrupted"
            if decision == "replay" and self._replay is not None:
                outcome = self._replay(action)
                if inspect.isawaitable(outcome):
                    outcome = await outcome
                ok, reason = outcome
            self._pipeline.resolve_action(
                action.role_id,
                action.turn_id,
                action.action_id,
                ok=ok,
                reason=reason,
            )
            results.append(
                ActionRecoveryResult(
                    action.action_id, decision, ok, reason
                )
            )
        return results

    def _decide(self, action: IncompleteAction) -> str:
        """读取策略决定；非法值按 interrupted 处理。"""
        if self._policy is None:
            return "replay" if self._replay is not None else "interrupted"
        decision = self._policy(action)
        if decision not in {"replay", "interrupted", "ignore"}:
            return "interrupted"
        return decision


__all__ = [
    "ActionRecoveryCoordinator",
    "ActionRecoveryResult",
]
