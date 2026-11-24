"""输出层对游戏的执行协议。真正接引擎时实现它（寻路/动画/对话气泡等）。"""

from typing import Protocol

from conversation.actions import Action


class GameOutputPort(Protocol):
    """游戏输出端口：执行中性动作。"""

    async def execute(self, role_id: str, action: Action) -> bool:
        """执行一个中性动作。返回 False = 游戏侧合理性检查未通过。"""
        ...
