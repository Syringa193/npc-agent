"""调度规则：ORDER/READY 合同、组合器与策略安装入口。

排序与就绪是两项独立策略：多个 ORDER 按注册顺序依次稳定排序，多个 READY
必须全部通过。核心默认规则是纯 FIFO + 全部就绪；可选策略的安装函数集中在
本模块末尾，Scheduler 负责实际组合。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from conversation.turn_events import HistoryCommitted, TurnAborted

from .causal import CausalPolicy
from .priority import AgingRule, PriorityRule
from .serial import SerialRule

if TYPE_CHECKING:
    from conversation.types import AdmissionTicket

log = logging.getLogger(__name__)

SchedulerOrder = Callable[[list["AdmissionTicket"]], list["AdmissionTicket"]]
SchedulerReadiness = Callable[["AdmissionTicket"], bool]


@runtime_checkable
class SchedulerRule(Protocol):
    """调度规则协议：排序 + 就绪判定。"""

    def order(
        self, tickets: list[AdmissionTicket]
    ) -> list[AdmissionTicket]:
        """返回排队票的派发候选顺序。"""
        ...

    def is_ready(self, ticket: AdmissionTicket) -> bool:
        """判断一张票此刻是否就绪（可否派发）。"""
        ...


class FifoRule:
    """默认规则：按全局回合序号 FIFO，全部就绪。"""

    def order(
        self, tickets: list[AdmissionTicket]
    ) -> list[AdmissionTicket]:
        """按 turn_seq 排序。"""
        return sorted(tickets, key=lambda r: r.token.turn_seq)

    def is_ready(self, ticket: AdmissionTicket) -> bool:
        """默认全部就绪。"""
        return True


class CompositeRule:
    """把多个排序与就绪策略组合成一条调度规则。"""

    def __init__(
        self,
        orders: Iterable[SchedulerOrder] = (),
        readiness: Iterable[SchedulerReadiness] = (),
    ) -> None:
        """保存独立策略链。"""
        self._orders = list(orders)
        self._readiness = list(readiness)

    def order(
        self, tickets: list[AdmissionTicket]
    ) -> list[AdmissionTicket]:
        """先 FIFO，再按注册顺序应用各个稳定排序策略。"""
        ordered = sorted(tickets, key=lambda ticket: ticket.token.turn_seq)
        for order in self._orders:
            try:
                candidate = order(list(ordered))
                if not isinstance(candidate, list):
                    raise TypeError("调度排序策略必须返回列表")
                expected = {ticket.ticket_id for ticket in ordered}
                actual = [ticket.ticket_id for ticket in candidate]
                if len(actual) != len(expected) or set(actual) != expected:
                    raise ValueError("调度排序策略必须返回全部排队票且不能重复")
            except Exception:
                log.exception("调度排序策略失败（保留当前顺序）")
                continue
            ordered = candidate
        return ordered

    def is_ready(self, ticket: AdmissionTicket) -> bool:
        """全部就绪策略通过才允许派发；异常按未就绪处理。"""
        for readiness in self._readiness:
            try:
                if not readiness(ticket):
                    return False
            except Exception:
                log.exception("调度就绪策略失败（请求保持持留）")
                return False
        return True


def install_causal(api: Any) -> None:
    """安装因果 READY、环防护与提交后唤醒。"""
    policy = CausalPolicy(wake=api.views.scheduler.wake)
    api.on_event(HistoryCommitted, policy.on_history_committed)
    api.on_event(TurnAborted, policy.on_turn_aborted)
    api.register_route_middleware(policy.route)
    api.register_scheduler_readiness(policy.is_ready)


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


def install_serial(api: Any) -> None:
    """安装全局单飞就绪规则。"""
    api.register_scheduler_readiness(SerialRule(api.views.scheduler).is_ready)


__all__ = [
    "CompositeRule",
    "FifoRule",
    "SchedulerOrder",
    "SchedulerReadiness",
    "SchedulerRule",
    "install_aging",
    "install_causal",
    "install_priority",
    "install_serial",
]
