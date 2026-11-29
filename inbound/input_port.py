"""游戏输入侧的可选读取与状态更新能力。"""

from typing import Any, Protocol

from conversation.role.types import GameView


class GameInputPort(Protocol):
    """角色上下文所需的最小输入能力：返回角色实际已知的游戏视图。"""

    def get_role_view(self, role_id: str) -> GameView | None:
        """返回角色已知视图；未知角色或无需视图时允许返回 None。"""
        ...


class StateUpdatePort(Protocol):
    """可选的廉价状态更新能力，由 StateUpdate 信号触发。"""

    def apply_state_update(self, updates: dict[str, Any]) -> None:
        """应用游戏侧状态变化。"""
        ...


class WorldStatePort(Protocol):
    """可选的世界状态读取能力，只供调试、UI 或游戏侧逻辑使用。"""

    def get_world_state(self) -> dict[str, Any]:
        """返回世界真实状态；框架不会把它直接注入角色上下文。"""
        ...
