"""游戏接入外层契约：最小 GameAdapter 与可选生命周期、状态端口。

角色视图读取和动作执行是必需能力；世界状态、廉价状态更新、启停和存档导入
导出分别可选。状态格式归游戏适配器，框架只规定调用时机。
"""

from typing import Any, Protocol

from inbound.input_port import GameInputPort
from outbound.output_port import GameOutputPort


class GameAdapter(GameInputPort, GameOutputPort, Protocol):
    """游戏适配器的最小必需能力：角色视图读取与动作执行。"""


class AdapterLifecycle(Protocol):
    """可选的游戏适配器生命周期。"""

    async def start(self) -> None:
        """打开适配器所需的游戏资源。"""
        ...

    async def stop(self) -> None:
        """释放适配器持有的游戏资源。"""
        ...


class GameStatePort(Protocol):
    """可选的游戏状态导入导出能力；具体格式由游戏适配器拥有。"""

    def export_state(self) -> dict[str, Any]:
        """返回游戏侧状态快照。"""
        ...

    def import_state(self, state: dict[str, Any]) -> None:
        """恢复游戏侧状态快照。"""
        ...
