"""调度器的输入契约：角色队列策略与角色运行时回合请求。

QueuePolicy 是调度器对“收不收、留多久、满了怎么办”的约束；它属于调度域，
由 runtime 在角色打开时从角色卡配置构造，role 域不再持有。
TurnRequest 是角色运行时交给调度器的唯一请求形态；scheduler 不需要认识 Role。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from npc_agent.shared.intent import WHEN_BUSY_DROP, WHEN_BUSY_WAIT, TurnIntent
from npc_agent.shared.turn import TurnToken


@dataclass(frozen=True)
class QueuePolicy:
    """一个角色的回合队列约束。

    只约束“收不收、留多久、满了怎么办”；队列内部的执行顺序是调度规则，
    默认 FIFO，插件可通过 PluginAPI.register_scheduler_rule 替换。
    """

    max_pending: int = 8
    ambient_when_busy: str = WHEN_BUSY_DROP
    direct_when_busy: str = WHEN_BUSY_WAIT
    overflow: str = "drop_lowest"  # drop_new | drop_lowest
    coalesce: str = "replace"  # none | drop_new | replace
    max_wait_seconds: float | None = 10.0

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "QueuePolicy":
        data = data or {}
        max_wait = data.get("max_wait_seconds")
        return cls(
            max_pending=max(0, int(data.get("max_pending", 8))),
            ambient_when_busy=str(
                data.get("ambient_when_busy", WHEN_BUSY_DROP)
            ),
            direct_when_busy=str(data.get("direct_when_busy", WHEN_BUSY_WAIT)),
            overflow=str(data.get("overflow", "drop_lowest")),
            coalesce=str(data.get("coalesce", "replace")),
            max_wait_seconds=(
                max(0.0, float(max_wait)) if max_wait is not None else None
            ),
        )


@dataclass(frozen=True)
class TurnRequest:
    """RoleRuntime 交给 scheduler 的调用请求。

    propagated 标记角色间传播回合：只有这类回合受级联步数预算与每角色配额
    约束（防无限传播）；直接对话/主动发起是游戏或角色的显式意图，不受此限。
    """

    role_id: str
    intent: TurnIntent
    token: TurnToken
    priority: int
    when_busy: str
    queue_policy: QueuePolicy
    cascade_id: int = 0
    propagated: bool = False
