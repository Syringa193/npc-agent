"""ordering 默认插件：因果就绪与全局 serial。"""

import asyncio
import unittest

from conversation.plugins.defaults.ordering import (
    SerialRule,
    CausalRule,
)
from conversation.scheduler import Scheduler, TurnRequest
from conversation.types import TurnToken
from conversation.types import Effect
from conversation.events import EventStream


def _request(seq: int, meta: dict | None = None) -> TurnRequest:
    """构造一条最小请求。"""
    return TurnRequest(
        role_id="a",
        intent_kind="react",
        token=TurnToken(f"a:{seq}", "a", seq, 0),
        trigger=Effect("test", "a", "activate"),
        meta=dict(meta or {}),
    )


class OrderingRulesTest(unittest.IsolatedAsyncioTestCase):
    """就绪规则与调度器联动。"""

    async def test_causal_rule_waits_for_dependency(self):
        """依赖尚未提交时请求不被派发；提交后 wake 放行。"""
        scratch: set[str] = set()
        probe = CausalRule(scratch)
        self.assertFalse(probe.is_ready(_request(1, {"depends_on": ["t0"]})))
        scratch.add("t0")
        self.assertTrue(probe.is_ready(_request(1, {"depends_on": ["t0"]})))

        committed: set[str] = set()
        rule = CausalRule(committed)
        scheduler = Scheduler(EventStream(), max_concurrent_turns=1)
        scheduler.set_rule(rule)
        started: list[str] = []
        gate = asyncio.Event()

        async def executor(request):
            """记录启动的 turn，并等待放行。"""
            started.append(request.token.turn_id)
            await gate.wait()
            return None

        task = asyncio.create_task(
            scheduler.schedule(
                _request(1, {"depends_on": ["t0"]}), executor=executor
            )
        )
        await asyncio.sleep(0.05)
        self.assertEqual(started, [])
        committed.add("t0")
        scheduler.wake()
        await asyncio.sleep(0.05)
        self.assertEqual(started, ["a:1"])
        gate.set()
        await task
        await scheduler.close()

    async def test_serial_rule_holds_while_inflight(self):
        """有在途回合时 serial 持留新请求。"""

        class View:
            """调度器快照替身。"""

            def __init__(self):
                """创建空的 inflight 列表。"""
                self.inflight = []

            def snapshot(self):
                """返回 inflight 快照。"""
                return {"inflight": list(self.inflight)}

        view = View()
        rule = SerialRule(view)
        request = _request(0)
        self.assertTrue(rule.is_ready(request))
        view.inflight = ["a:0"]
        self.assertFalse(rule.is_ready(request))
        view.inflight = []
        self.assertTrue(rule.is_ready(request))
