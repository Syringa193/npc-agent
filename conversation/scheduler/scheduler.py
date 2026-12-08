"""调度器：一条全局 FIFO 等待队列 + N 个匿名执行槽。

只回答“何时、按什么顺序、占多少资源”，不决定激活——激活与准入是角色
RoleRuntime 的事。调度器不认识 Role/RoleRuntime，只消费 AdmissionTicket
与 executor 回调；叫号（调用 executor）之前，工作还不是 Turn。

- 默认顺序是 FIFO、全部就绪；插件通过独立 ORDER/READY 接缝组合策略。
- 可选 base_rule 装配多角色调度策略；默认不启用，单角色只看到 FIFO。
- 派发规则：按规则给出的顺序取**第一个就绪**的票（持留的跳过），
  N 个槽并行；就绪变化时插件调 wake() 触发重扫。
- 单角色单票由 RoleRuntime 保证；调度器不按角色去重。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass

from conversation.role.types import TurnAbortedError, TurnPhase
from conversation.turn_events import TicketQueued, TurnAborted
from conversation.types import AdmissionTicket, EventStream, TurnResult

from .rules import (
    CompositeRule,
    FifoRule,
    SchedulerOrder,
    SchedulerReadiness,
    SchedulerRule,
)

log = logging.getLogger(__name__)

TicketExecutor = Callable[[AdmissionTicket], Awaitable["TurnResult | None"]]


class QueueFullError(RuntimeError):
    """排队票超过上限时由调度器抛出，调用方负责记录丢弃事实。"""

    def __init__(self, reason: str) -> None:
        """保存稳定原因，供上层记录和观测。"""
        super().__init__(reason)
        self.reason = reason


@dataclass
class _QueuedTicket:
    """调度器内部的一张排队票。"""

    ticket: AdmissionTicket
    executor: TicketExecutor
    future: asyncio.Future
    cancelled: bool = False


class Scheduler:
    """单 FIFO + N 匿名槽的调度器，只消费 AdmissionTicket。

    不知道角色准入，也不创建 Turn；按 ORDER 取第一个 READY 票，N 槽并行。
    被 READY 持留的票仍在队列但不算 idle 的“可派发忙”，撤销只影响未叫号票。
    基础规则与插件规则都可用 ORDER/READY 组件交给本类组合，调用方不需要
    自行构造 CompositeRule。
    """

    def __init__(
        self,
        events: EventStream,
        *,
        max_concurrent_turns: int = 4,
        base_rule: SchedulerRule | None = None,
        max_queued: int | None = None,
        queue_policy: str = "discard",
        queue_timeout_seconds: float | None = None,
    ) -> None:
        """初始化队列、槽上限、可选基础规则与背压策略。"""
        if queue_policy not in {"discard", "stall"}:
            raise ValueError("queue_policy 必须是 discard/stall")
        self._events = events
        self._limit = max(1, int(max_concurrent_turns))
        self._queue: list[_QueuedTicket] = []
        self._inflight: set[str] = set()
        self._tasks: set[asyncio.Task] = set()
        self._base_rule: SchedulerRule = base_rule or FifoRule()
        self._plugin_rule: SchedulerRule | None = None
        self._rule: SchedulerRule = self._base_rule
        self._max_queued = (
            max(0, int(max_queued)) if max_queued is not None else None
        )
        self._queue_policy = queue_policy
        if self._queue_policy == "stall" and self._max_queued == 0:
            raise ValueError("queue_policy=stall 要求 max_queued 大于 0")
        self._queue_timeout = (
            max(0.0, float(queue_timeout_seconds))
            if queue_timeout_seconds is not None
            else None
        )
        self._capacity = asyncio.Event()
        self._capacity.set()
        self._state_event = asyncio.Event()
        self._queue_dropped = 0
        self._closed = False

    @property
    def state_event(self) -> asyncio.Event:
        """队列/在途状态变化的等待事件；等待方应在检查谓词前捕获当前事件。"""
        return self._state_event

    def _notify_state(self) -> None:
        """唤醒等待调度状态变化的协程；每次通知换一个新事件避免丢唤醒。"""
        event = self._state_event
        self._state_event = asyncio.Event()
        event.set()

    # -- 规则 ------------------------------------------------------------
    def set_base_rule(self, rule: SchedulerRule | None) -> None:
        """替换内置基础规则；None 恢复 FIFO，插件规则保持不变。"""
        self._base_rule = rule or FifoRule()
        self._refresh_rule()
        self.wake()

    def set_base_components(
        self,
        *,
        orders: Iterable[SchedulerOrder] = (),
        readiness: Iterable[SchedulerReadiness] = (),
    ) -> None:
        """用 ORDER/READY 组件替换基础规则；空组件恢复 FIFO。"""
        orders = tuple(orders)
        readiness = tuple(readiness)
        if not orders and not readiness:
            self.set_base_rule(None)
            return
        self.set_base_rule(
            CompositeRule(orders=orders, readiness=readiness)
        )

    def set_rule(self, rule: SchedulerRule | None) -> Callable[[], None]:
        """叠加插件规则；None 撤销叠加。返回恢复上一插件规则的句柄。"""
        previous = self._plugin_rule
        self._plugin_rule = rule
        self._refresh_rule()
        self.wake()

        def restore() -> None:
            """恢复调用 set_rule 之前的插件规则。"""
            self.set_rule(previous)

        return restore

    def set_plugin_components(
        self,
        *,
        orders: Iterable[SchedulerOrder] = (),
        readiness: Iterable[SchedulerReadiness] = (),
    ) -> Callable[[], None]:
        """叠加插件 ORDER/READY 组件；空组件撤销叠加并返回恢复句柄。"""
        orders = tuple(orders)
        readiness = tuple(readiness)
        rule = (
            CompositeRule(orders=orders, readiness=readiness)
            if orders or readiness
            else None
        )
        return self.set_rule(rule)

    def _refresh_rule(self) -> None:
        """把基础规则与插件规则组合成当前有效规则。"""
        if self._plugin_rule is None:
            self._rule = self._base_rule
            return
        base = self._base_rule
        plugin = self._plugin_rule
        self._rule = CompositeRule(
            orders=(base.order, plugin.order),
            readiness=(base.is_ready, plugin.is_ready),
        )

    @property
    def rule(self) -> SchedulerRule:
        """当前有效调度规则。"""
        return self._rule

    # -- 入队与派发 ------------------------------------------------------
    async def schedule(
        self,
        ticket: AdmissionTicket,
        *,
        executor: TicketExecutor,
        cancel_check: Callable[[str], bool] | None = None,
    ) -> TurnResult | None:
        """入队并等待叫号结果（被撤销则返回 None）。

        cancel_check 在容量等待前后各复查一次；它覆盖调用方发票与调度器
        入队之间的取消窗口，调度器仍不解释取消原因。
        """
        if self._closed:
            raise RuntimeError("Scheduler 已关闭")
        ticket_id = ticket.ticket_id
        if ticket_id in self._inflight or any(
            entry.ticket.ticket_id == ticket_id for entry in self._queue
        ):
            raise ValueError(f"取餐票已在调度器中: {ticket_id}")
        if cancel_check is not None and cancel_check(ticket_id):
            return None
        await self._ensure_capacity()
        if cancel_check is not None and cancel_check(ticket_id):
            return None
        loop = asyncio.get_running_loop()
        entry = _QueuedTicket(
            ticket=ticket,
            executor=executor,
            future=loop.create_future(),
        )
        self._queue.append(entry)
        self._refresh_capacity()
        self._notify_state()
        try:
            await self._events.emit(
                TicketQueued(ticket.role_id, ticket.ticket_id)
            )
            self._try_dispatch()
            return await entry.future
        except asyncio.CancelledError:
            if entry in self._queue:
                self._queue.remove(entry)
                entry.cancelled = True
            self._refresh_capacity()
            self._notify_state()
            if not entry.future.done():
                entry.future.set_result(None)
            raise
        except Exception:
            if entry in self._queue:
                self._queue.remove(entry)
                entry.cancelled = True
                self._refresh_capacity()
                self._notify_state()
            if not entry.future.done():
                entry.future.set_result(None)
            raise

    def _queued_count(self) -> int:
        """返回仍可派发的排队票数量；已撤销票不计入上限。"""
        return sum(1 for entry in self._queue if not entry.cancelled)

    def _refresh_capacity(self) -> None:
        """队列长度变化后唤醒等待容量的调用方。"""
        if self._max_queued is None or self._queued_count() < self._max_queued:
            self._capacity.set()
        else:
            self._capacity.clear()

    async def _ensure_capacity(self) -> None:
        """按 discard/stall 策略处理排队上限。"""
        limit = self._max_queued
        if limit is None or self._queued_count() < limit:
            return
        if self._queue_policy == "discard":
            self._queue_dropped += 1
            raise QueueFullError("queue_full")
        while self._queued_count() >= limit:
            if self._closed:
                raise QueueFullError("scheduler_closed")
            self._capacity.clear()
            if self._queued_count() < limit:
                break
            try:
                if self._queue_timeout is None:
                    await self._capacity.wait()
                else:
                    await asyncio.wait_for(
                        self._capacity.wait(), self._queue_timeout
                    )
            except asyncio.TimeoutError as exc:
                self._queue_dropped += 1
                raise QueueFullError("queue_timeout") from exc
        if self._closed:
            raise QueueFullError("scheduler_closed")

    def _try_dispatch(self) -> None:
        """在有空槽时派发第一个就绪票；持留的跳过。"""
        if self._closed:
            return
        dispatched = False
        while len(self._inflight) < self._limit:
            entry = self._pick_ready()
            if entry is None:
                break
            self._queue.remove(entry)
            self._refresh_capacity()
            ticket_id = entry.ticket.ticket_id
            self._inflight.add(ticket_id)
            task = asyncio.create_task(self._run(entry))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            dispatched = True
        if dispatched:
            self._notify_state()

    def _pick_ready(self) -> _QueuedTicket | None:
        """按规则顺序取第一个就绪且未撤销的票；规则故障安全降级。"""
        alive = [e for e in self._queue if not e.cancelled]
        if not alive:
            return None
        try:
            ordered = self._rule.order([entry.ticket for entry in alive])
            expected = {entry.ticket.ticket_id for entry in alive}
            actual = [ticket.ticket_id for ticket in ordered]
            if (
                not isinstance(ordered, list)
                or len(actual) != len(expected)
                or set(actual) != expected
            ):
                raise ValueError("调度规则必须返回全部排队票且不能重复")
        except Exception:
            log.exception("调度排序失败（回退 FIFO）")
            ordered = sorted(
                (entry.ticket for entry in alive),
                key=lambda ticket: ticket.token.turn_seq,
            )
        by_ticket = {entry.ticket.ticket_id: entry for entry in alive}
        for ticket in ordered:
            entry = by_ticket.get(ticket.ticket_id)
            if entry is None:
                continue
            try:
                ready = self._rule.is_ready(ticket)
            except Exception:
                log.exception("调度就绪规则失败（请求保持持留）")
                continue
            if ready:
                return entry
        return None

    async def _run(self, entry: _QueuedTicket) -> None:
        """叫号并执行一张票，落定 future 后触发下一次派发。"""
        ticket_id = entry.ticket.ticket_id
        result: TurnResult | None = None
        try:
            result = await entry.executor(entry.ticket)
        except TurnAbortedError as exc:
            await self._abort(entry.ticket, exc)
        except Exception:
            log.exception("[%s] 取餐票执行异常", entry.ticket.role_id)
            await self._abort(
                entry.ticket,
                TurnAbortedError("取餐票执行异常", reason="error"),
            )
        finally:
            self._inflight.discard(ticket_id)
            if not entry.future.done():
                entry.future.set_result(result)
            self._notify_state()
            self._try_dispatch()

    async def _abort(
        self, ticket: AdmissionTicket, error: TurnAbortedError
    ) -> None:
        """发出中止事实；正常 Turn 会自行发 TurnAborted。"""
        phase = error.phase or TurnPhase.ABORTED
        await self._events.emit(
            TurnAborted(
                role_id=ticket.role_id,
                turn_id=ticket.token.turn_id,
                phase=phase,
                reason=error.reason,
            )
        )

    # -- 取消与查询 ------------------------------------------------------
    def cancel_queued(self, role_id: str) -> list[str]:
        """撤回角色全部排队票（不涉及活跃 Turn）；返回被撤销票号。"""
        removed = [
            e
            for e in self._queue
            if e.ticket.role_id == role_id and not e.cancelled
        ]
        self._cancel_entries(removed)
        return [e.ticket.ticket_id for e in removed]

    def cancel_queued_all(self) -> None:
        """撤回全部排队票（关闭时用）。"""
        self._cancel_entries(list(self._queue))

    def _cancel_entries(self, entries: list[_QueuedTicket]) -> None:
        """撤销给定排队项并落定等待中的 schedule 调用。"""
        for entry in entries:
            self._queue.remove(entry)
            entry.cancelled = True
            if not entry.future.done():
                entry.future.set_result(None)
        if entries:
            self._refresh_capacity()
            self._notify_state()

    def wake(self) -> None:
        """就绪条件可能变化：重扫队列。排序/就绪插件调用。"""
        self._try_dispatch()

    def queued_tickets(self, role_id: str) -> list[AdmissionTicket]:
        """返回角色当前排队票。"""
        return [
            e.ticket
            for e in self._queue
            if e.ticket.role_id == role_id and not e.cancelled
        ]

    def is_held(self, ticket_id: str) -> bool:
        """票仍在队列且未被当前 READY 规则放行。

        尚在发票与入队之间、已叫号或已撤销的票返回 False，调用方应按
        "尚未收敛"处理；规则异常时按持留处理，与调度器的 fail-safe 一致。
        """
        for entry in self._queue:
            if entry.ticket.ticket_id != ticket_id or entry.cancelled:
                continue
            try:
                return not self._rule.is_ready(entry.ticket)
            except Exception:
                return True
        return False

    @property
    def inflight_count(self) -> int:
        """当前占槽执行中的票数；READY 规则只需计数，不必复制快照。"""
        return len(self._inflight)

    @property
    def idle(self) -> bool:
        """没有在途票且没有可派发票；被就绪规则持留的票不算忙。

        持留票在等外部 ready 条件而非执行资源，因此 wait_idle 不会为它阻塞；
        一旦 wake 后可派发，idle 立即变为 False。
        """
        if self._inflight:
            return False
        return self._pick_ready() is None

    # -- 观测与收尾 ------------------------------------------------------
    def snapshot(self) -> dict:
        """返回队列与槽位快照。"""
        return {
            "limit": self._limit,
            "inflight": sorted(self._inflight),
            "max_queued": self._max_queued,
            "queue_policy": self._queue_policy,
            "queue_dropped": self._queue_dropped,
            "queued": [
                {
                    "role_id": e.ticket.role_id,
                    "ticket_id": e.ticket.ticket_id,
                }
                for e in self._queue
                if not e.cancelled
            ],
            "rule": type(self._rule).__name__,
            "base_rule": type(self._base_rule).__name__,
        }

    async def close(self) -> None:
        """关闭调度器：取消排队与在途任务，并等待执行器真正退出。"""
        self._closed = True
        self.cancel_queued_all()
        self._capacity.set()
        current = asyncio.current_task()
        tasks = [task for task in self._tasks if task is not current]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
