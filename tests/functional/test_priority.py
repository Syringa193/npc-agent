"""优先级与 aging：工作 meta 透传和按等待时间增长。"""

import tempfile
import unittest
from unittest.mock import patch

from conversation.plugins.defaults.priority import AgingRule, PriorityRule
from conversation.types import Effect, TurnRequest, TurnToken
from tests.support.harness import build as build_scenario


class CapturingRule:
    """记录进入调度规则的请求。"""

    def __init__(self) -> None:
        """创建请求列表。"""
        self.requests = []

    def order(self, requests):
        """保持顺序并记录请求。"""
        self.requests.extend(requests)
        return list(requests)

    def is_ready(self, request):
        """全部就绪。"""
        return True


def _request(seq: int, priority: int, enqueued_at: float) -> TurnRequest:
    """构造带优先级与入队时间的请求。"""
    return TurnRequest(
        role_id=f"r{seq}",
        intent_kind="react",
        token=TurnToken(f"r{seq}:{seq}", f"r{seq}", seq, 0),
        trigger=Effect("test", f"r{seq}", "activate"),
        meta={"priority": priority},
        enqueued_at=enqueued_at,
    )


class PriorityTest(unittest.IsolatedAsyncioTestCase):
    """普通输入与 aging 排序。"""

    async def test_perceived_meta_reaches_scheduler(self):
        """perceive_role 的显式 meta 原样到达 TurnRequest。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            rule = CapturingRule()
            h.stack.api.register_scheduler_order(rule.order)
            await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好"},
                source_id="player",
                intent="reply",
                meta={"priority": 77, "depends_on": ["t0"]},
            )
            self.assertEqual(rule.requests[-1].meta, {"priority": 77, "depends_on": ["t0"]})

    async def test_aging_uses_each_request_wait_and_caps_boost(self):
        """等待更久的低优先级请求可以反超，增益不超过 max_boost。"""
        rule = AgingRule(aging_seconds=30.0, max_boost=100)
        high = _request(1, 10, 900.0)
        low = _request(2, 0, 0.0)
        very_low = _request(3, -200, 0.0)
        with patch("conversation.plugins.defaults.priority.time.monotonic", return_value=390.0):
            ordered = rule.order([high, low, very_low])
        self.assertEqual([request.token.turn_id for request in ordered], ["r2:2", "r1:1", "r3:3"])

        with patch("conversation.plugins.defaults.priority.time.monotonic", return_value=10_000.0):
            ordered = rule.order([high, low, very_low])
        self.assertEqual([request.token.turn_id for request in ordered], ["r1:1", "r2:2", "r3:3"])

    async def test_priority_rule_remains_stable(self):
        """固定优先级规则按优先级降序、到达顺序升序。"""
        rule = PriorityRule()
        requests = [_request(2, 1, 0.0), _request(1, 1, 0.0), _request(3, 9, 0.0)]
        self.assertEqual(
            [request.token.turn_id for request in rule.order(requests)],
            ["r3:3", "r1:1", "r2:2"],
        )
