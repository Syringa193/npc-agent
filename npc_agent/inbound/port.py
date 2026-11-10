"""输入层对游戏的读取协议。真正接引擎时实现它，会话层无感。

只负责"读"：世界状态快照（供上下文组装）与应用状态更新（廉价路径）。
引擎事件到中性事件的转换也属输入层，适配实现暂缓。
"""

from typing import Any, Protocol


class GameInputPort(Protocol):
    def get_state(self) -> dict[str, Any]:
        """世界状态快照，供上下文组装（易变槽）。"""
        ...

    def apply_state_update(self, updates: dict[str, Any]) -> None:
        """廉价路径：应用 StateUpdate 事件。"""
        ...