"""默认调度规则：FIFO，只保证先来的请求不被打乱。

调度顺序是可变的表层策略：插件通过 PluginAPI.register_scheduler_rule 注册
自己的规则（优先级、aging 等），核心只保留最简单的 FIFO。规则签名：

    rule(role_id, entries, now) -> list[QueuedTurn]

返回的列表就是下一批执行顺序；核心不再假设任何优先级语义。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from npc_agent.conversation.scheduler.queue import QueuedTurn

SchedulerRule = Callable[[str, list["QueuedTurn"], float], list["QueuedTurn"]]


def fifo_rule(
    role_id: str, entries: list["QueuedTurn"], now: float
) -> list["QueuedTurn"]:
    return sorted(entries, key=lambda entry: entry.token.turn_seq)
