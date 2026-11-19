"""scheduler：调度策略与资源（纯调度域，不依赖 role/graph）。

- scheduler.py：门面（准入裁决 + cascade 预算 + LLM 并发槽）；
- request.py：QueuePolicy / TurnRequest 输入契约；
- turn_scheduler.py / queue.py / lane.py：队列、lane、TTL、drain；
- rules.py：默认 FIFO 调度规则（插件可注册自定义规则）。

激活决策由 runtime 做出；scheduler 只接收 runtime 的 TurnRequest 并发放资源许可。
这里只决定何时、按什么顺序、占多少资源。
"""

from .queue import Admission, QueuedTurn, TurnQueue
from .request import TurnRequest, QueuePolicy
from .scheduler import Scheduler

__all__ = [
    "Admission",
    "TurnRequest",
    "QueuedTurn",
    "QueuePolicy",
    "Scheduler",
    "TurnQueue",
]
