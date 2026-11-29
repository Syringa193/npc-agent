"""优先级调度：固定优先级与按等待时间增长的 aging。

只读取 `meta.priority` 与 `AdmissionTicket.enqueued_at`，不判断角色关系或
因果依赖；可与 causal/serial 的 READY 规则独立组合。
"""

from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from conversation.types import AdmissionTicket


class PriorityRule:
    """按 meta.priority 降序、到达顺序升序排列。"""

    def order(
        self, tickets: list["AdmissionTicket"]
    ) -> list["AdmissionTicket"]:
        """返回排序后的派发候选。"""
        return sorted(
            tickets,
            key=lambda r: (
                -_priority(r.meta),
                r.token.turn_seq,
            ),
        )

    def is_ready(self, ticket: "AdmissionTicket") -> bool:
        """默认全部就绪。"""
        return True

    def snapshot(self) -> dict[str, Any]:
        """返回固定优先级策略的观测快照。"""
        return {"kind": "priority"}


class AgingRule:
    """按每个请求的入队等待时间增长优先级，并限制最大增益。"""

    def __init__(
        self, *, aging_seconds: float = 30.0, max_boost: int = 100
    ) -> None:
        """设置增益周期与上限；非法周期回退默认，非法上限按 0。"""
        try:
            self._aging_seconds = float(aging_seconds)
        except (TypeError, ValueError, OverflowError):
            self._aging_seconds = 30.0
        if not math.isfinite(self._aging_seconds):
            self._aging_seconds = 30.0
        try:
            self._max_boost = max(0, int(max_boost))
        except (TypeError, ValueError, OverflowError):
            self._max_boost = 0

    def order(
        self, tickets: list["AdmissionTicket"]
    ) -> list["AdmissionTicket"]:
        """按 aging 后的有效优先级排序；同分保持到达顺序。"""
        now = time.monotonic()
        return sorted(
            tickets,
            key=lambda ticket: (
                -(
                    _priority(ticket.meta)
                    + _boost(
                        now - ticket.enqueued_at,
                        self._aging_seconds,
                        self._max_boost,
                    )
                ),
                ticket.token.turn_seq,
            ),
        )

    def is_ready(self, ticket: "AdmissionTicket") -> bool:
        """默认全部就绪。"""
        return True

    def snapshot(self) -> dict[str, Any]:
        """返回 aging 策略的观测快照。"""
        return {
            "kind": "aging",
            "aging_seconds": self._aging_seconds,
            "max_boost": self._max_boost,
        }


def _priority(meta: dict[str, Any]) -> int:
    """读取整数优先级；布尔与非法值按 0，避免单票拖垮整条排序链。"""
    value = meta.get("priority", 0)
    if isinstance(value, bool):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return 0


def _boost(waited: float, aging_seconds: float, max_boost: int) -> int:
    """把非负等待时间换算为封顶的整数增益。"""
    waited = max(0.0, waited)
    if aging_seconds <= 0:
        return max_boost if waited else 0
    return min(max_boost, int(waited / aging_seconds))


def install_priority(api: Any) -> None:
    """安装固定优先级排序策略。"""
    api.register_scheduler_order(PriorityRule().order)


def install_aging(
    api: Any, *, aging_seconds: float = 30.0, max_boost: int = 100
) -> None:
    """安装按请求等待时间增长的 aging 排序策略。"""
    api.register_scheduler_order(
        AgingRule(
            aging_seconds=aging_seconds, max_boost=max_boost
        ).order
    )


__all__ = [
    "AgingRule",
    "PriorityRule",
    "install_aging",
    "install_priority",
]
