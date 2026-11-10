"""入站中性事件：输入层把引擎事件转换成这些类型，交给会话层。

不是每个事件都值得调 LLM：PlayerSpoke 触发对话回合，
StateUpdate 走廉价路径（只更新状态）。
"""

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class PlayerSpoke:
    """玩家对某个 NPC 说话 -> 触发一次对话回合。"""

    npc_id: str
    text: str
    player_id: str = "player"


@dataclass(frozen=True)
class StateUpdate:
    """世界状态变化 -> 只更新游戏状态，不调 LLM。"""

    updates: dict[str, Any] = field(default_factory=dict)


InboundEvent = PlayerSpoke | StateUpdate