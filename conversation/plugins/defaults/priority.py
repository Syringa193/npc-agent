"""默认优先级插件：按 request.meta["priority"] 排序（可选 aging）。

只注册 SchedulerOrder，就绪判定由其它插件独立组合；因此可以与因果依赖、
全局单飞等 SchedulerReadiness 同时安装。
"""

from __future__ import annotations

import time
from typing import Any


class PriorityRule:
    """按 meta.priority 降序、到达顺序升序排列。"""

    def order(self, requests):
        """返回排序后的派发候选。"""
        return sorted(
            requests,
            key=lambda r: (
                -int(r.meta.get("priority", 0)),
                r.token.turn_seq,
            ),
        )

    def is_ready(self, request) -> bool:
        """默认全部就绪。"""
        return True


class AgingRule:
    """按每个请求的入队等待时间增长优先级，并限制最大增益。"""

    def __init__(
        self, *, aging_seconds: float = 30.0, max_boost: int = 100
    ) -> None:
        """设置增益周期与上限。"""
        self._aging_seconds = float(aging_seconds)
        self._max_boost = max(0, int(max_boost))

    def order(self, requests):
        """按 aging 后的有效优先级排序；同分保持到达顺序。"""
        now = time.monotonic()
        return sorted(
            requests,
            key=lambda request: (
                -(
                    int(request.meta.get("priority", 0))
                    + self._boost(now - request.enqueued_at)
                ),
                request.token.turn_seq,
            ),
        )

    def _boost(self, waited: float) -> int:
        """把非负等待时间换算为封顶的整数增益。"""
        waited = max(0.0, waited)
        if self._aging_seconds <= 0:
            return self._max_boost if waited else 0
        return min(
            self._max_boost,
            int(waited / self._aging_seconds),
        )

    def is_ready(self, request) -> bool:
        """默认全部就绪。"""
        return True


def install_priority_ordering(api: Any) -> None:
    """安装纯优先级排序策略。"""
    api.register_scheduler_order(PriorityRule().order)


def install_aging_ordering(
    api: Any, *, aging_seconds: float = 30.0, max_boost: int = 100
) -> None:
    """安装按请求等待时间增长的 aging 排序策略。"""
    api.register_scheduler_order(
        AgingRule(
            aging_seconds=aging_seconds, max_boost=max_boost
        ).order
    )
