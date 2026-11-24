"""调度器：一条全局 FIFO 等待队列 + N 个匿名执行槽。

只回答“何时、按什么顺序、占多少资源”，不决定激活——激活是节点
（RoleRuntime）的事。调度器不认识 Role/RoleRuntime，只消费 TurnRequest
与 executor 回调。

- 默认顺序是 FIFO、全部就绪；插件通过独立 ORDER/READY 接缝组合策略。
- 派发规则：按规则给出的顺序取**第一个就绪**的请求（持留的跳过），
  N 个槽并行；就绪变化时插件调 wake() 触发重扫。
- 单角色单槽位由 RoleRuntime 保证；调度器不按角色去重。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from conversation.types import TurnRequest
from conversation.scheduler.rules import FifoRule, SchedulerRule
from conversation.types import TurnAbortedError
from conversation.events import EventStream
from conversation.types import TurnPhase, TurnResult
from conversation.turn_events import TurnAborted, TurnQueued

log = logging.getLogger(__name__)

TurnExecutor = Callable[[TurnRequest], Awaitable["TurnResult | None"]]


@dataclass
class _Queued:
    """调度器内部的一条排队请求。"""

    request: TurnRequest
    executor: TurnExecutor
    future: asyncio.Future
    cancelled: bool = field(default=False)


class Scheduler:
    """单 FIFO + N 匿名槽的调度器。"""

    def __init__(
        self,
        events: EventStream,
        *,
        max_concurrent_turns: int = 4,
    ) -> None:
        """初始化队列、槽上限与默认 FIFO 规则。"""
        self._events = events
        self._limit = max(1, int(max_concurrent_turns))
        self._queue: list[_Queued] = []
        self._inflight: set[str] = set()
        self._tasks: set[asyncio.Task] = set()
        self._rule: SchedulerRule = FifoRule()
        self._changed = asyncio.Event()
        self._closed = False

    # -- 规则 ------------------------------------------------------------
    def set_rule(self, rule: SchedulerRule | None) -> Callable[[], None]:
        """替换调度规则；None 恢复默认 FIFO。返回恢复上一规则的句柄。"""
        previous = self._rule
        self._rule = rule or FifoRule()
        self.wake()
        return lambda: self.set_rule(previous)

    @property
    def rule(self) -> SchedulerRule:
        """当前调度规则。"""
        return self._rule

    # -- 入队与派发 ------------------------------------------------------
    async def schedule(
        self,
        request: TurnRequest,
        *,
        executor: TurnExecutor,
    ) -> TurnResult | None:
        """入队并等待本回合结果（被取消/顶替则返回 None）。"""
        loop = asyncio.get_running_loop()
        entry = _Queued(
            request=request,
            executor=executor,
            future=loop.create_future(),
        )
        self._queue.append(entry)
        self._changed.set()
        await self._events.emit(
            TurnQueued(
                request.role_id,
                request.token.turn_id,
                request.intent_kind,
            )
        )
        self._try_dispatch()
        return await entry.future

    def _try_dispatch(self) -> None:
        """在有空槽时派发第一个就绪请求；持留的跳过。"""
        if self._closed:
            return
        while len(self._inflight) < self._limit:
            entry = self._pick_ready()
            if entry is None:
                break
            self._queue.remove(entry)
            turn_id = entry.request.token.turn_id
            self._inflight.add(turn_id)
            task = asyncio.create_task(self._run(entry))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    def _pick_ready(self) -> _Queued | None:
        """按规则顺序取第一个就绪且未取消的请求。"""
        alive = [e for e in self._queue if not e.cancelled]
        if not alive:
            return None
        ordered = self._rule.order([e.request for e in alive])
        by_turn = {e.request.token.turn_id: e for e in alive}
        for request in ordered:
            entry = by_turn.get(request.token.turn_id)
            if entry is not None and self._rule.is_ready(request):
                return entry
        return None

    async def _run(self, entry: _Queued) -> None:
        """执行一条请求，落定 future 并触发下一次派发。"""
        turn_id = entry.request.token.turn_id
        result: TurnResult | None = None
        try:
            result = await entry.executor(entry.request)
        except TurnAbortedError as exc:
            await self._abort(entry.request, exc)
        except asyncio.CancelledError:
            if entry.cancelled:
                result = None
            else:
                raise
        except Exception:
            log.exception("[%s] 回合异常", entry.request.role_id)
            await self._abort(
                entry.request,
                TurnAbortedError("回合异常", reason="error"),
            )
        finally:
            self._inflight.discard(turn_id)
            if not entry.future.done():
                entry.future.set_result(result)
            self._changed.set()
            self._try_dispatch()

    async def _abort(self, request: TurnRequest, error: TurnAbortedError) -> None:
        """发出回合中止事实。"""
        phase = error.phase or TurnPhase.ABORTED
        await self._events.emit(
            TurnAborted(
                request.role_id,
                phase,
                turn_id=request.token.turn_id,
                reason=error.reason,
            )
        )

    # -- 取消与查询 ------------------------------------------------------
    def cancel_queued(self, role_id: str) -> list[str]:
        """撤回角色全部排队请求（不涉及运行中）；返回被取消的 turn_id。"""
        removed = [e for e in self._queue if e.request.role_id == role_id and not e.cancelled]
        for entry in removed:
            self._queue.remove(entry)
            entry.cancelled = True
            if not entry.future.done():
                entry.future.set_result(None)
        self._changed.set()
        return [e.request.token.turn_id for e in removed]

    def queued_turns(self, role_id: str) -> list[TurnRequest]:
        """返回角色当前排队请求。"""
        return [
            e.request
            for e in self._queue
            if e.request.role_id == role_id and not e.cancelled
        ]

    def wake(self) -> None:
        """就绪条件可能变化：重扫队列。排序/就绪插件调用。"""
        self._changed.set()
        self._try_dispatch()

    @property
    def idle(self) -> bool:
        """没有运行中回合且没有可派发的就绪请求。

        被插件持留（is_ready=False）的排队请求不计入“忙”：它们是在等
        ready 条件，而不是在等资源。
        """
        if self._inflight:
            return False
        return self._pick_ready() is None

    async def wait_idle(self) -> None:
        """等待系统进入静止（无运行中、无可派发请求）。"""
        while not self.idle:
            self._changed.clear()
            if self.idle:
                return
            await self._changed.wait()

    # -- 观测与收尾 ------------------------------------------------------
    def snapshot(self) -> dict:
        """返回队列与槽位快照。"""
        return {
            "limit": self._limit,
            "inflight": sorted(self._inflight),
            "queued": [
                {
                    "role_id": e.request.role_id,
                    "turn_id": e.request.token.turn_id,
                    "intent_kind": e.request.intent_kind,
                }
                for e in self._queue
                if not e.cancelled
            ],
            "rule": type(self._rule).__name__,
        }

    async def close(self) -> None:
        """关闭调度器：取消排队与运行中任务。"""
        self._closed = True
        self.cancel_queued_all()
        for task in list(self._tasks):
            task.cancel()
        self._changed.set()

    def cancel_queued_all(self) -> None:
        """撤回全部排队请求（关闭时用）。"""
        for entry in list(self._queue):
            self._queue.remove(entry)
            entry.cancelled = True
            if not entry.future.done():
                entry.future.set_result(None)
