"""scheduler：调度策略（纯调度域，不依赖 role/graph）。

- scheduler.py：单 FIFO + N 匿名槽的调度器；
- rules.py：SchedulerRule（ORDER + READY）与默认纯 FIFO 规则；
- TurnRequest 在 conversation/types.py（节点↔调度器合同）。

激活决策由 runtime 节点做出；scheduler 只接收 TurnRequest 并发放执行许可。
"""

from conversation.types import TurnRequest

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
    "TurnRequest",
]
