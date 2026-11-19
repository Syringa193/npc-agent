"""角色回合队列：准入、合并、TTL 与容量约束。

队列只负责“哪些回合值得留下、按什么顺序执行”，不做激活判断，
也不调用 LLM。默认顺序是 FIFO；执行顺序是可插拔的调度规则
（SchedulerRule），由插件通过 PluginAPI 注册。

控制面（Interrupt/SetStartMode/Despawn）会绕过它直接清空。
"""

import asyncio
import time
from dataclasses import dataclass, field

from npc_agent.conversation.scheduler.rules import SchedulerRule, fifo_rule
from npc_agent.conversation.scheduler.request import QueuePolicy
from npc_agent.shared.intent import TurnIntent
from npc_agent.shared.turn import TurnToken


@dataclass
class QueuedTurn:
    """一个等待执行的回合。future 让提交方可以 await 到结果或撤回。"""

    token: TurnToken
    intent: TurnIntent
    priority: int
    future: asyncio.Future
    coalesce_key: str | None = None
    enqueued_at: float = field(default_factory=time.perf_counter)
    deadline: float | None = None
    lane_name: str = ""
    lane_ticket: int = -1


@dataclass
class Admission:
    """一次入队尝试的结果；replaced 里的旧回合需要由调用方发取消事件。"""

    accepted: bool
    queued_turn: QueuedTurn
    replaced: list[QueuedTurn] = field(default_factory=list)
    coalesced: bool = False
    reason: str = ""


class TurnQueue:
    def __init__(
        self,
        role_id: str,
        policy: QueuePolicy | None = None,
        rule: SchedulerRule | None = None,
    ) -> None:
        self._role_id = role_id
        self._policy = policy or QueuePolicy()
        self._rule: SchedulerRule = rule or fifo_rule
        self._entries: list[QueuedTurn] = []

    @property
    def policy(self) -> QueuePolicy:
        return self._policy

    def set_policy(self, policy: QueuePolicy) -> None:
        self._policy = policy

    @property
    def entries(self) -> list[QueuedTurn]:
        return list(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    def set_rule(self, rule: SchedulerRule | None) -> None:
        self._rule = rule or fifo_rule
        self._sort(time.perf_counter())

    def _ordered(self, now: float) -> list[QueuedTurn]:
        return list(self._rule(self._role_id, list(self._entries), now))

    def _sort(self, now: float) -> None:
        self._entries = self._ordered(now)

    def enqueue(self, queued_turn: QueuedTurn) -> Admission:
        now = time.perf_counter()
        if queued_turn.deadline is not None and queued_turn.deadline <= now:
            return Admission(False, queued_turn, reason="expired")

        replaced: list[QueuedTurn] = []
        coalesced = False
        if queued_turn.coalesce_key and self._policy.coalesce != "none":
            matches = [
                e
                for e in self._entries
                if e.coalesce_key == queued_turn.coalesce_key
            ]
            if matches and self._policy.coalesce == "drop_new":
                return Admission(False, queued_turn, reason="coalesced")
            if matches:
                for old in matches:
                    self._remove(old)
                    self._resolve(old)
                    replaced.append(old)
                coalesced = True

        max_pending = self._policy.max_pending
        if max_pending > 0 and len(self._entries) >= max_pending:
            if self._policy.overflow == "drop_new":
                return Admission(
                    False, queued_turn, replaced, coalesced, "queue_full"
                )
            ordered = self._rule(
                self._role_id, [*self._entries, queued_turn], now
            )
            if not ordered or ordered[-1] is queued_turn:
                return Admission(
                    False, queued_turn, replaced, coalesced, "queue_full"
                )
            lowest = ordered[-1]
            self._remove(lowest)
            self._resolve(lowest)
            replaced.append(lowest)

        self._entries.append(queued_turn)
        self._sort(now)
        return Admission(True, queued_turn, replaced, coalesced, "accepted")

    def dequeue(self, now: float | None = None) -> QueuedTurn | None:
        if not self._entries:
            return None
        self._sort(time.perf_counter() if now is None else now)
        return self._entries.pop(0)

    def expire(self, now: float | None = None) -> list[QueuedTurn]:
        now = time.perf_counter() if now is None else now
        expired = [
            e
            for e in self._entries
            if e.deadline is not None and e.deadline <= now
        ]
        for queued_turn in expired:
            self._remove(queued_turn)
            self._resolve(queued_turn)
        return expired

    def cancel_all(self) -> list[QueuedTurn]:
        entries = self._entries
        self._entries = []
        for queued_turn in entries:
            self._resolve(queued_turn)
        return entries

    def snapshot(self) -> list[dict]:
        entries = self._ordered(time.perf_counter())
        return [
            {
                "turn_id": e.token.turn_id,
                "intent_kind": e.intent.kind,
                "priority": e.priority,
                "coalesce_key": e.coalesce_key,
            }
            for e in entries
        ]

    def _remove(self, queued_turn: QueuedTurn) -> None:
        if queued_turn in self._entries:
            self._entries.remove(queued_turn)

    @staticmethod
    def _resolve(queued_turn: QueuedTurn) -> None:
        if not queued_turn.future.done():
            queued_turn.future.set_result(None)
