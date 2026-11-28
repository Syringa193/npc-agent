"""输出层对游戏的执行协议与中性回执。"""

from dataclasses import dataclass, field
from typing import Any, Protocol

from conversation.actions import Action


@dataclass(frozen=True)
class ActionResult:
    """游戏执行一个动作后的中性回执。"""

    ok: bool
    reason: str = ""
    handle: str | None = None
    data: dict[str, Any] = field(default_factory=dict)


class GameOutputPort(Protocol):
    """游戏输出端口：执行中性动作并返回结构化回执。"""

    async def execute(self, role_id: str, action: Action) -> ActionResult:
        """执行一个中性动作；ok=False 时通过 reason 说明拒绝原因。"""
        ...
