"""调度规则：默认 FIFO，插件规则可自由改序。"""

import asyncio
import unittest

from npc_agent.conversation.scheduler.rules import fifo_rule
from npc_agent.conversation.scheduler.queue import QueuedTurn, TurnQueue
from npc_agent.conversation.scheduler import QueuePolicy
from npc_agent.conversation.plugins.reference.priority import priority_rule
from npc_agent.shared.intent import TurnIntent
from npc_agent.shared.turn import TurnToken


def _entry(seq: int, priority: int = 0) -> QueuedTurn:
    token = TurnToken(f"t{seq}", "role", seq, 0)
    return QueuedTurn(
        token=token,
        intent=TurnIntent(kind="react"),
        priority=priority,
        future=asyncio.get_running_loop().create_future(),
    )


class SchedulerRuleTest(unittest.IsolatedAsyncioTestCase):
    async def test_default_is_fifo(self):
        queue = TurnQueue("role", QueuePolicy(), fifo_rule)
        first = _entry(1, priority=10)
        second = _entry(2, priority=100)
        queue.enqueue(first)
        queue.enqueue(second)
        self.assertIs(queue.dequeue(), first)
        self.assertIs(queue.dequeue(), second)

    async def test_plugin_rule_reorders(self):
        queue = TurnQueue("role", QueuePolicy(), priority_rule)
        low = _entry(1, priority=10)
        high = _entry(2, priority=100)
        queue.enqueue(low)
        queue.enqueue(high)
        self.assertIs(queue.dequeue(), high)
        self.assertIs(queue.dequeue(), low)

    async def test_drop_lowest_uses_rule(self):
        queue = TurnQueue(
            "role",
            QueuePolicy(max_pending=1, overflow="drop_lowest"),
            priority_rule,
        )
        low = _entry(1, priority=10)
        high = _entry(2, priority=100)
        queue.enqueue(low)
        admission = queue.enqueue(high)
        self.assertTrue(admission.accepted)
        self.assertEqual(admission.replaced, [low])
        self.assertIs(queue.dequeue(), high)


if __name__ == "__main__":
    unittest.main()
