"""调度器门面：队列/排序策略 + 资源预算 + LLM 并发槽。

调度器只回答“何时、按什么顺序、占多少资源”，**不决定激活**——激活是角色
运行时自己的事（收到激活消息后向调度器排队 TurnRequest）。

- turns：回合队列、lane、TTL 与执行顺序（execution/queue/lane/ordering）；
- cascade 预算：每个外部输入级联一个步数预算 + 每角色配额，防无限传播；
- LLM 并发槽：统一持有 API 资源，回合执行只申请/释放。

默认顺序是 FIFO；插件通过 register_scheduler_rule 替换调度规则。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from npc_agent.conversation.scheduler.rules import SchedulerRule
from npc_agent.conversation.scheduler.queue import QueuedTurn
from npc_agent.conversation.scheduler.request import QueuePolicy
from npc_agent.conversation.scheduler.turn_scheduler import TurnScheduler
from npc_agent.shared.turn import EventDropped

if TYPE_CHECKING:
    from npc_agent.shared.events import EventStream
    from npc_agent.shared.turn import TurnResult


class Scheduler:
    def __init__(
        self,
        events: "EventStream",
        *,
        max_steps: int = 24,
        max_turns_per_role: int = 0,
        max_concurrent_llm_requests: int = 4,
    ) -> None:
        self._events = events
        self.turns = TurnScheduler(events)
        self._max_steps = max(1, max_steps)
        self._max_turns_per_role = max(0, max_turns_per_role)
        self._cascade_id = 0
        self._steps = 0
        self._role_steps: dict[str, int] = {}
        self._llm_limit = max(1, int(max_concurrent_llm_requests))
        self._llm_slots = asyncio.Semaphore(self._llm_limit)
        self._llm_inflight = 0

    # -- 成员与 lane -----------------------------------------------------
    def ensure_role(self, role_id: str, policy: QueuePolicy) -> None:
        self.turns.join(role_id, policy)

    def leave(self, role_id: str) -> None:
        self.turns.leave(role_id)

    def set_lane(self, role_id: str, lane_name: str) -> None:
        self.turns.set_lane(role_id, lane_name)

    def update_queue_policy(self, role_id: str, policy: QueuePolicy) -> None:
        self.turns.update_policy(role_id, policy)

    def lane_of(self, role_id: str) -> str | None:
        return self.turns.lane_of(role_id)

    async def schedule(self, request, *, executor) -> "TurnResult | None":
        """裁决一个回合请求：资源/预算由调度器自己判断，节点只发请求。

        传播回合（propagated）受级联步数预算与每角色配额约束；超限直接拒绝
        并发 EventDropped。LLM 并发槽占用作为忙时丢弃依据传给队列准入。
        """
        if request.propagated:
            description = (
                request.intent.trigger.description
                if request.intent.trigger
                else (request.intent.goal or "")
            )
            if not self.budget_left():
                await self._events.emit(
                    EventDropped(request.role_id, "budget", description)
                )
                return None
            if self.role_at_cap(request.role_id):
                await self._events.emit(
                    EventDropped(request.role_id, "speaker_quota", description)
                )
                return None
        return await self.turns.schedule(
            request, budget_full=self.llm_busy, executor=executor
        )

    def cancel_queued(self, role_id: str) -> list[QueuedTurn]:
        return self.turns.cancel_queued(role_id)

    def queued_turns(self, role_id: str) -> list[QueuedTurn]:
        return self.turns.queued_turns(role_id)

    def set_rule(self, rule: SchedulerRule | None) -> "Callable[[], None]":
        """替换调度规则；None 恢复 FIFO。返回恢复上一规则的句柄。"""
        previous = self.turns.rule
        self.turns.set_rule(rule)

        def restore() -> None:
            self.turns.set_rule(previous)

        return restore

    # -- cascade 预算 ----------------------------------------------------
    def begin_cascade(self, cascade_id: int) -> None:
        self._cascade_id = cascade_id
        self._steps = 0
        self._role_steps.clear()

    def note_turn(self, role_id: str) -> None:
        self._steps += 1
        self._role_steps[role_id] = self._role_steps.get(role_id, 0) + 1

    def budget_left(self) -> bool:
        return self._steps < self._max_steps

    def role_at_cap(self, role_id: str) -> bool:
        return (
            self._max_turns_per_role > 0
            and self._role_steps.get(role_id, 0) >= self._max_turns_per_role
        )

    @property
    def cascade_id(self) -> int:
        return self._cascade_id

    @property
    def steps(self) -> int:
        return self._steps

    # -- API 资源 --------------------------------------------------------
    @asynccontextmanager
    async def llm_slot(self):
        async with self._llm_slots:
            self._llm_inflight += 1
            try:
                yield
            finally:
                self._llm_inflight -= 1

    @property
    def llm_busy(self) -> bool:
        return self._llm_inflight >= self._llm_limit

    def snapshot(self) -> dict:
        data = self.turns.snapshot()
        data["budget"] = {
            "cascade_id": self._cascade_id,
            "steps": self._steps,
            "max_steps": self._max_steps,
            "max_turns_per_role": self._max_turns_per_role,
            "role_steps": dict(self._role_steps),
        }
        data["resources"] = {
            "llm_limit": self._llm_limit,
            "llm_inflight": self._llm_inflight,
        }
        return data