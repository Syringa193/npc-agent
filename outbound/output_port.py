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


class StreamingGameOutputPort(GameOutputPort, Protocol):
    """可选输出能力：台词可以按增量片段交付，动作仍逐条 execute。

    `stream_say` 每次收到一个文本片段，游戏按顺序追加呈现即可；框架仍把整段
    Say 作为一个已执行动作记录，传播与历史不会看到多个片段。未启用流式时，
    完整台词会作为单个片段调用同一方法。
    """

    async def stream_say(
        self, role_id: str, text: str, turn_id: str = ""
    ) -> ActionResult:
        """追加一个台词片段，返回该片段的执行回执。"""
        ...
