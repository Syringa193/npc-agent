"""参考调度规则插件：固定优先级 / 优先级 + aging。

核心默认只保证 FIFO；需要更复杂的顺序时，把这里的规则注册给
PluginAPI.register_scheduler_rule 即可。规则只改队列内部顺序，
不改变激活、预算与 lane 语义。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from npc_agent.conversation.scheduler.queue import QueuedTurn


def priority_rule(
    role_id: str, entries: list["QueuedTurn"], now: float
) -> list["QueuedTurn"]:
    return sorted(
        entries, key=lambda entry: (-entry.priority, entry.token.turn_seq)
    )


@dataclass(frozen=True)
class AgingRule:
    aging_seconds: float = 30.0
    max_boost: int = 100

    def __call__(
        self, role_id: str, entries: list["QueuedTurn"], now: float
    ) -> list["QueuedTurn"]:
        def key(entry: "QueuedTurn") -> tuple:
            waited = max(0.0, now - entry.enqueued_at)
            boost = min(self.max_boost, int(waited / self.aging_seconds))
            return (-(entry.priority + boost), entry.token.turn_seq)

        return sorted(entries, key=key)


def install_priority_ordering(api: Any) -> None:
    api.register_scheduler_rule(priority_rule)


def install_aging_ordering(
    api: Any, *, aging_seconds: float = 30.0, max_boost: int = 100
) -> None:
    api.register_scheduler_rule(AgingRule(aging_seconds, max_boost))
