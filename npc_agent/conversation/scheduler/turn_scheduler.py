"""回合调度器：队列、lane、drain 与执行顺序。

只负责“何时、按什么顺序”执行；回合内部怎么组装上下文、怎么调模型由
运行时注入的 executor 决定。调度器自己持有队列与 drain 状态，不读写角色
运行时的 phase/token/task；runtime 自己负责回合态与取消。

默认顺序是 FIFO；执行顺序由可插拔的 SchedulerRule 决定（插件注册）。
lane 覆盖“A 在 B 后面”的串行需求。依赖 DAG、说话人选择、抢话规则仍暂缓。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from npc_agent.conversation.scheduler.lane import Lane
from npc_agent.conversation.scheduler.rules import SchedulerRule, fifo_rule
from npc_agent.conversation.scheduler.queue import Admission, QueuedTurn, TurnQueue
from npc_agent.conversation.scheduler.request import TurnRequest, QueuePolicy
from npc_agent.shared.events import EventStream
from npc_agent.shared.intent import REPLY, TurnIntent, WHEN_BUSY_DROP, WHEN_BUSY_WAIT
from npc_agent.shared.turn import (
    EventDropped,
    TurnAborted,
    TurnAbortedError,
    TurnCanceled,
    TurnPhase,
    TurnQueued,
    TurnResult,
    TurnToken,
)

log = logging.getLogger(__name__)

TurnExecutor = Callable[[TurnRequest], Awaitable["TurnResult | None"]]


class TurnScheduler:
    def __init__(self, events: EventStream) -> None:
        self._events = events
        self._queues: dict[str, TurnQueue] = {}
        self._role_lanes: dict[str, str] = {}
        self._lanes: dict[str, Lane] = {}
        self._draining: set[str] = set()
        self._rule: SchedulerRule = fifo_rule

    # ------------------------------------------------------------------
    # 成员与 lane
    # ------------------------------------------------------------------

    def join(
        self,
        role_id: str,
        policy: QueuePolicy,
        lane: str | None = None,
    ) -> None:
        self._queues.setdefault(role_id, TurnQueue(role_id, policy, self._rule))
        # 已经显式 set_lane 过的角色，不因后续 ensure_role 被重置
        if lane is not None or role_id not in self._role_lanes:
            self.set_lane(role_id, lane or role_id)

    def set_rule(self, rule: SchedulerRule | None) -> None:
        self._rule = rule or fifo_rule
        for queue in self._queues.values():
            queue.set_rule(self._rule)

    def update_policy(self, role_id: str, policy: QueuePolicy) -> None:
        queue = self._queues.get(role_id)
        if queue is not None:
            queue.set_policy(policy)

    @property
    def rule(self) -> SchedulerRule:
        return self._rule

    def set_lane(self, role_id: str, lane_name: str) -> None:
        self._role_lanes[role_id] = lane_name
        self._lanes.setdefault(lane_name, Lane(lane_name))

    def leave(self, role_id: str) -> None:
        self._queues.pop(role_id, None)
        self._role_lanes.pop(role_id, None)
        self._draining.discard(role_id)

    def lane_of(self, role_id: str) -> str | None:
        return self._role_lanes.get(role_id)

    # ------------------------------------------------------------------
    # 调度
    # ------------------------------------------------------------------

    async def schedule(
        self,
        request: TurnRequest,
        *,
        budget_full: bool,
        executor: TurnExecutor,
    ) -> TurnResult | None:
        role_id = request.role_id
        intent = request.intent
        token = request.token
        priority = request.priority
        when_busy = request.when_busy
        policy = request.queue_policy
        if intent.kind == REPLY:
            when_busy = policy.direct_when_busy
        elif when_busy == WHEN_BUSY_DROP:
            when_busy = policy.ambient_when_busy

        busy = role_id in self._draining or bool(self.queued_turns(role_id))
        if when_busy == WHEN_BUSY_DROP and (busy or budget_full):
            if budget_full and not busy:
                reason = "budget"
            elif role_id in self._draining:
                reason = "busy"
            else:
                reason = "queued"
            description = (
                intent.trigger.description if intent.trigger else (intent.goal or "")
            )
            log.info("[%s] 环境事件丢弃（%s）: %s", role_id, reason, description)
            await self._events.emit(EventDropped(role_id, reason, description))
            return None

        lane_name = self._role_lanes.get(role_id) or role_id
        lane = self._lanes.setdefault(lane_name, Lane(lane_name))
        ticket = lane.reserve()
        entry = QueuedTurn(
            token=token,
            intent=intent,
            priority=priority,
            future=asyncio.get_running_loop().create_future(),
            coalesce_key=intent.coalesce_key,
            lane_name=lane_name,
            lane_ticket=ticket,
        )
        if intent.kind != REPLY and policy.max_wait_seconds is not None:
            entry.deadline = entry.enqueued_at + policy.max_wait_seconds

        admission = self.enqueue(role_id, entry)
        if admission is None:
            log.error("[%s] 角色不在调度器中，回合无法入队", role_id)
            self._release_entry(entry)
            entry.future.set_result(None)
            return None
        for old in admission.replaced:
            self._release_entry(old)
            await self._events.emit(
                TurnCanceled(
                    role_id,
                    old.token.turn_id,
                    TurnPhase.QUEUED,
                    "coalesced" if admission.coalesced else "queue_overflow",
                )
            )
        if not admission.accepted:
            self._release_entry(entry)
            if not entry.future.done():
                entry.future.set_result(None)
            description = (
                intent.trigger.description if intent.trigger else (intent.goal or "")
            )
            log.info("[%s] 回合未入队（%s）: %s", role_id, admission.reason, description)
            await self._events.emit(
                EventDropped(role_id, admission.reason, description)
            )
            return None

        should_drain = role_id not in self._draining
        if should_drain:
            self._draining.add(role_id)
        if busy or admission.replaced:
            await self._events.emit(
                TurnQueued(
                    role_id,
                    token.turn_id,
                    intent.kind,
                    priority,
                    "busy" if role_id in self._draining else "queued",
                )
            )
        if should_drain:
            try:
                await self._drain(role_id, executor)
            finally:
                self._draining.discard(role_id)
        return await entry.future

    async def _drain(self, role_id: str, executor: TurnExecutor) -> None:
        """单角色 drainer：按排序策略处理队列，同一时刻只有一个。"""
        policy = self._queues[role_id].policy
        while True:
            for expired in self.expire_queued(role_id):
                await self._events.emit(
                    TurnCanceled(
                        expired.token.role_id,
                        expired.token.turn_id,
                        TurnPhase.QUEUED,
                        "expired",
                    )
                )
            entry = self.dequeue(role_id)
            if entry is None:
                break
            if entry.future.done():
                self._release_entry(entry)
                continue

            lane = self._lanes.get(entry.lane_name)
            turn_task: asyncio.Task | None = None
            result: TurnResult | None = None
            try:
                if lane is not None:
                    await lane.wait(entry.lane_ticket)
                if entry.future.done():
                    continue
                request = TurnRequest(
                    role_id=role_id,
                    intent=entry.intent,
                    token=entry.token,
                    priority=entry.priority,
                    when_busy=WHEN_BUSY_WAIT,
                    queue_policy=policy,
                    cascade_id=entry.token.cascade_id,
                )
                turn_task = asyncio.create_task(executor(request))
                result = await turn_task
            except TurnAbortedError as exc:
                await self._abort(entry.token, exc)
                result = None
            except asyncio.CancelledError:
                if turn_task is not None and turn_task.cancelled():
                    # 角色节点取消了自己的回合（覆盖/控制面），继续 drain。
                    await self._abort(
                        entry.token,
                        TurnAbortedError("任务被取消", reason="cancelled"),
                    )
                    result = None
                else:
                    if turn_task is not None and not turn_task.done():
                        turn_task.cancel()
                    if not entry.future.done():
                        entry.future.cancel()
                    raise  # 外部取消必须向上传播，不能吞
            except Exception:
                log.exception("[%s] 回合异常", entry.token.role_id)
                await self._abort(
                    entry.token,
                    TurnAbortedError("回合异常", reason="error"),
                )
                result = None
            finally:
                self._release_entry(entry)
                if not entry.future.done():
                    entry.future.set_result(result)

    async def _abort(
        self,
        token: TurnToken,
        error: TurnAbortedError | None = None,
    ) -> None:
        phase = error.phase if error is not None and error.phase else TurnPhase.ABORTED
        reason = error.reason if error is not None else "aborted"
        log.info("[%s] 回合中止于 %s（%s）", token.role_id, phase.value, reason)
        await self._events.emit(
            TurnAborted(
                token.role_id,
                phase,
                turn_id=token.turn_id,
                reason=reason,
            )
        )

    # ------------------------------------------------------------------
    # 队列访问
    # ------------------------------------------------------------------

    def queued_turns(self, role_id: str) -> list[QueuedTurn]:
        queue = self._queues.get(role_id)
        return queue.entries if queue is not None else []

    def enqueue(self, role_id: str, queued_turn: QueuedTurn) -> Admission | None:
        queue = self._queues.get(role_id)
        return queue.enqueue(queued_turn) if queue is not None else None

    def dequeue(self, role_id: str) -> QueuedTurn | None:
        queue = self._queues.get(role_id)
        return queue.dequeue() if queue is not None else None

    def expire_queued(self, role_id: str) -> list[QueuedTurn]:
        queue = self._queues.get(role_id)
        expired = queue.expire() if queue is not None else []
        for entry in expired:
            self._release_entry(entry)
        return expired

    def cancel_queued(self, role_id: str) -> list[QueuedTurn]:
        queue = self._queues.get(role_id)
        canceled = queue.cancel_all() if queue is not None else []
        for entry in canceled:
            self._release_entry(entry)
        return canceled

    def _release_entry(self, entry: QueuedTurn) -> None:
        if entry.lane_ticket < 0:
            return
        lane = self._lanes.get(entry.lane_name)
        if lane is not None:
            lane.advance(entry.lane_ticket)
        entry.lane_ticket = -1

    def snapshot(self) -> dict:
        return {
            "role_lanes": dict(self._role_lanes),
            "lanes": {
                name: lane.snapshot() for name, lane in self._lanes.items()
            },
            "queues": {
                role_id: queue.snapshot()
                for role_id, queue in self._queues.items()
            },
        }
