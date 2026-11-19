"""输入层：适配外界游戏，提取有用信息传入内部。

职责边界：引擎事件 -> 中性事件（shared.inputs）、读取世界状态、廉价路径分流。
按组/区域预分发是可选参考件，见 conversation/plugins/reference/groups.py。
"""

from .adapters import (
    BroadcastAdapter,
    EngineEvent,
    InputAdapter,
    direct_event,
    group_resolver,
)
from .ports import GameInputPort

__all__ = [
    "GameInputPort",
    "InputAdapter",
    "EngineEvent",
    "BroadcastAdapter",
    "direct_event",
    "group_resolver",
]