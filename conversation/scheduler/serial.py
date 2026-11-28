"""全局单飞：有在途回合时持留新请求，静止后放行。

与因果、优先级正交；只读取调度器的 inflight 投影，不修改排队票。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from conversation.types import AdmissionTicket


class SerialRule:
    """全局单飞：有在途回合时持留新请求，静止后放行。"""

    def __init__(self, scheduler_view: Any) -> None:
        """绑定调度器只读视图（读 inflight）。"""
        self._view = scheduler_view

    def order(
        self, tickets: list["AdmissionTicket"]
    ) -> list["AdmissionTicket"]:
        """按到达顺序排序。"""
        return sorted(tickets, key=lambda r: r.token.turn_seq)

    def is_ready(self, ticket: "AdmissionTicket") -> bool:
        """没有在途回合时放行。"""
        return not self._view.snapshot().get("inflight")


def install_serial(api: Any) -> None:
    """安装全局单飞就绪规则。"""
    api.register_scheduler_readiness(SerialRule(api.views.scheduler).is_ready)


__all__ = ["SerialRule", "install_serial"]
