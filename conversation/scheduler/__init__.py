"""scheduler：单角色 FIFO + N 槽核心与可选多角色规则。

Scheduler 只消费 AdmissionTicket 并发放执行许可，不决定激活或创建 Turn；默认
FIFO/全部就绪。causal/priority/serial 通过 rules.py 的安装入口显式装配，
单角色运行时不加载。
"""

from .rules import (
    SchedulerOrder,
    SchedulerReadiness,
    SchedulerRule,
    install_aging,
    install_causal,
    install_priority,
    install_serial,
)
from .scheduler import QueueFullError, Scheduler

__all__ = [
    "QueueFullError",
    "Scheduler",
    "SchedulerOrder",
    "SchedulerReadiness",
    "SchedulerRule",
    "install_aging",
    "install_causal",
    "install_priority",
    "install_serial",
]
