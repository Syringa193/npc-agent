"""scheduler：单角色 FIFO + N 槽核心与可选多角色规则。

Scheduler 只消费 AdmissionTicket 并发放执行许可，不决定激活或创建 Turn；默认
FIFO/全部就绪。causal/priority/serial 是显式装配的正交策略，单角色运行时不加载。
"""

from conversation.types import AdmissionTicket

from .rules import (
    CompositeRule,
    FifoRule,
    SchedulerOrder,
    SchedulerReadiness,
    SchedulerRule,
)
from .scheduler import Scheduler

__all__ = [
    "CompositeRule",
    "FifoRule",
    "Scheduler",
    "SchedulerOrder",
    "SchedulerReadiness",
    "SchedulerRule",
    "AdmissionTicket",
]
