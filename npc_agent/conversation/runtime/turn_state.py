"""角色运行时的回合执行状态：只属于 RoleRuntime，不属于基础角色状态。

基础角色状态只保留激活状态；phase/activation/token/task/abort 这些回合态
集中在这里，让输入/输出膜不必背负角色回合机制。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from npc_agent.shared.turn import TurnAbortedError, TurnPhase, TurnToken


@dataclass
class TurnState:
    phase: TurnPhase = TurnPhase.IDLE
    activation: int = 0
    current_token: TurnToken | None = None
    current_task: asyncio.Task | None = None
    cancel_requested: bool = False
    abort_requested: bool = False
    abort_reason: str = "aborted"
    reload_requested: bool = False

    def bump_activation(self) -> int:
        self.activation += 1
        return self.activation

    def request_reload(self) -> None:
        """运行中（提交前）被新激活取代：断内层 API、原地重载，不重新排队。"""
        self.reload_requested = True

    def consume_reload(self) -> bool:
        requested = self.reload_requested
        self.reload_requested = False
        return requested

    def clear_reload(self) -> None:
        self.reload_requested = False

    def precommit(self) -> bool:
        return self.current_token is not None and self.phase not in (
            TurnPhase.DISPATCHING,
            TurnPhase.COMPLETED,
        )

    def request_abort(self, reason: str = "aborted") -> None:
        self.abort_requested = True
        self.abort_reason = reason

    def reset_abort(self) -> None:
        self.abort_requested = False
        self.abort_reason = "aborted"

    def cancel_current_task(self) -> bool:
        """硬取消当前回合任务；进入 DISPATCHING 后是提交点，不再取消。"""
        task = self.current_task
        if task is None or task.done():
            return False
        if self.phase in (TurnPhase.DISPATCHING, TurnPhase.COMPLETED):
            return False
        self.cancel_requested = True
        task.cancel()
        return True

    def consume_cancel_request(self) -> bool:
        requested = self.cancel_requested
        self.cancel_requested = False
        return requested

    def clear_cancel_request(self) -> None:
        self.cancel_requested = False

    def interrupt(self, reason: str = "interrupted") -> bool:
        """中断正在进行的回合；空闲时无副作用。"""
        if self.current_token is None:
            return False
        self.request_abort(reason)
        self.cancel_current_task()
        return True

    def raise_if_aborted(self) -> None:
        if self.abort_requested:
            reason = self.abort_reason
            self.reset_abort()
            raise TurnAbortedError(
                "角色节点的回合被中止", reason=reason, phase=self.phase
            )

    def raise_if_token_invalid(self, token: TurnToken) -> None:
        if token.activation != self.activation:
            raise TurnAbortedError(
                "角色节点的回合已被更新的触发取代",
                reason="superseded",
                phase=self.phase,
            )
        self.raise_if_aborted()

    def snapshot(self) -> dict:
        return {
            "phase": self.phase.value,
            "activation": self.activation,
            "turn_id": (
                self.current_token.turn_id if self.current_token is not None else ""
            ),
            "abort_requested": self.abort_requested,
        }
