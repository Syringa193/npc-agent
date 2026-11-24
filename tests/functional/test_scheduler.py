"""调度器：单 FIFO + N 匿名槽、ORDER/READY、取消与唤醒。"""

import asyncio
import unittest

from conversation.scheduler import CompositeRule, Scheduler, TurnRequest
from conversation.types import TurnToken
from conversation.types import Effect
from conversation.events import EventStream


def _request(seq: int, role_id: str = "a", meta: dict | None = None):
    """构造一条最小回合请求。"""
    return TurnRequest(
        role_id=role_id,
        intent_kind="react",
        token=TurnToken(f"{role_id}:{seq}", role_id, seq, 0),
        trigger=Effect("test", role_id, "activate"),
        meta=dict(meta or {}),
    )


class _GatedExecutor:
    """记录启动顺序并在闸门处等待的执行器。"""

    def __init__(self, name: str, started: list[str]) -> None:
        """保存名字与启动记录表。"""
        self.name = name
        self.started = started
        self.gate = asyncio.Event()

    async def __call__(self, request):
        """记录启动后等待放行。"""
        self.started.append(self.name)
        await self.gate.wait()
        return None


class SchedulerTest(unittest.IsolatedAsyncioTestCase):
    """调度器行为。"""

    async def test_fifo_and_concurrency_limit(self):
        """并发上限 N；第 N+1 个等槽位释放后按到达顺序进入。"""
        scheduler = Scheduler(EventStream(), max_concurrent_turns=2)
        started: list[str] = []
        executors = {
            name: _GatedExecutor(name, started) for name in ("a", "b", "c")
        }
        tasks = []
        for index, name in enumerate(("a", "b", "c")):
            request = _request(index, role_id=name)
            tasks.append(
                asyncio.create_task(
                    scheduler.schedule(request, executor=executors[name])
                )
            )
        await asyncio.sleep(0.05)
        self.assertEqual(started, ["a", "b"])
        executors["a"].gate.set()
        await asyncio.sleep(0.05)
        self.assertEqual(started, ["a", "b", "c"])
        executors["b"].gate.set()
        executors["c"].gate.set()
        await asyncio.gather(*tasks)
        await scheduler.close()

    async def test_order_rule_priority(self):
        """ORDER 规则可重排队列：优先级高的先派发。"""
        scheduler = Scheduler(EventStream(), max_concurrent_turns=1)

        class PriorityRule:
            """按 meta.priority 降序的测试规则。"""

            def order(self, requests):
                """按优先级降序排序。"""
                return sorted(
                    requests, key=lambda r: -int(r.meta.get("priority", 0))
                )

            def is_ready(self, request):
                """始终就绪。"""
                return True

        scheduler.set_rule(PriorityRule())
        started: list[str] = []
        first = _GatedExecutor("a", started)
        second = _GatedExecutor("b", started)
        third = _GatedExecutor("c", started)
        first_task = asyncio.create_task(
            scheduler.schedule(_request(0, "a"), executor=first)
        )
        await asyncio.sleep(0.02)
        task_b = asyncio.create_task(
            scheduler.schedule(
                _request(1, "b", {"priority": 1}), executor=second
            )
        )
        task_c = asyncio.create_task(
            scheduler.schedule(
                _request(2, "c", {"priority": 9}), executor=third
            )
        )
        await asyncio.sleep(0.02)
        first.gate.set()
        await asyncio.sleep(0.05)
        self.assertEqual(started[:2], ["a", "c"])
        third.gate.set()
        await asyncio.sleep(0.02)
        self.assertEqual(started, ["a", "c", "b"])
        second.gate.set()
        await asyncio.gather(first_task, task_b, task_c)
        await scheduler.close()

    async def test_ready_hold_and_wake(self):
        """READY=False 的请求被持留；wake 后按队列位置派发。"""
        scheduler = Scheduler(EventStream(), max_concurrent_turns=1)
        ready: set[str] = set()

        class DependencyRule:
            """按 ready 集合判断就绪的测试规则。"""

            def order(self, requests):
                """按到达序号排序。"""
                return sorted(requests, key=lambda r: r.token.turn_seq)

            def is_ready(self, request):
                """仅当 turn_id 在 ready 集合中时就绪。"""
                return request.token.turn_id in ready

        scheduler.set_rule(DependencyRule())
        started: list[str] = []
        executor = _GatedExecutor("a", started)
        task = asyncio.create_task(
            scheduler.schedule(_request(0, "a"), executor=executor)
        )
        await asyncio.sleep(0.05)
        self.assertEqual(started, [])
        ready.add("a:0")
        scheduler.wake()
        await asyncio.sleep(0.05)
        self.assertEqual(started, ["a"])
        executor.gate.set()
        await task
        await scheduler.close()

    async def test_order_and_readiness_compose(self):
        """高优先级但未就绪的请求不会阻塞已就绪请求。"""
        scheduler = Scheduler(EventStream(), max_concurrent_turns=1)
        ready = {"b:1"}
        rule = CompositeRule(
            orders=[
                lambda requests: sorted(
                    requests,
                    key=lambda request: -int(
                        request.meta.get("priority", 0)
                    ),
                )
            ],
            readiness=[
                lambda request: request.token.turn_id in ready
            ],
        )
        scheduler.set_rule(rule)
        started: list[str] = []
        high = _GatedExecutor("a", started)
        low = _GatedExecutor("b", started)
        high_task = asyncio.create_task(
            scheduler.schedule(
                _request(0, "a", {"priority": 10}), executor=high
            )
        )
        low_task = asyncio.create_task(
            scheduler.schedule(
                _request(1, "b", {"priority": 0}), executor=low
            )
        )
        await asyncio.sleep(0.05)
        self.assertEqual(started, ["b"])
        ready.add("a:0")
        scheduler.wake()
        low.gate.set()
        await asyncio.sleep(0.05)
        self.assertEqual(started, ["b", "a"])
        high.gate.set()
        await asyncio.gather(high_task, low_task)
        await scheduler.close()

    async def test_cancel_queued_resolves_none(self):
        """取消排队请求：从队列移除且回执以 None 结束。"""
        scheduler = Scheduler(EventStream(), max_concurrent_turns=1)
        started: list[str] = []
        first = _GatedExecutor("a", started)
        first_task = asyncio.create_task(
            scheduler.schedule(_request(0, "a"), executor=first)
        )
        await asyncio.sleep(0.02)
        second = _GatedExecutor("b", started)
        second_task = asyncio.create_task(
            scheduler.schedule(_request(1, "b"), executor=second)
        )
        await asyncio.sleep(0.02)
        canceled = scheduler.cancel_queued("b")
        self.assertEqual(canceled, ["b:1"])
        self.assertIsNone(await second_task)
        first.gate.set()
        await first_task
        await scheduler.close()
