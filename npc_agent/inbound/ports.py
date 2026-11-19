"""输入层对游戏的读取协议。真正接引擎时实现它，会话层无感。

只负责"读"：世界状态快照（供调试/UI）与角色可见状态视图（供上下文组装），
以及廉价路径的状态更新。引擎事件到中性事件的转换在 inbound/adapters.py。
"""

from typing import Any, Protocol


class GameInputPort(Protocol):
    def get_world_state(self) -> dict[str, Any]:
        """世界真实状态：只供调试/UI/游戏侧逻辑，绝不直接进角色上下文。"""
        ...

    def get_role_view(self, role_id: str) -> dict[str, Any]:
        """该角色已知的状态视图，供上下文组装（易变槽）。

        由游戏适配层负责感知（视野/听觉/调查），返回角色实际能知道的内容；
        框架不会把 get_world_state 传给角色。
        """
        ...

    def apply_state_update(self, updates: dict[str, Any]) -> None:
        """廉价路径：应用 StateUpdate 事件。"""
        ...
