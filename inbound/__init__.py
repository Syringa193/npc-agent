"""输入层：适配外界游戏，提取有用信息传入内部。

职责边界：引擎事件 -> 中性事件（conversation.types）、读取世界状态、廉价路径分流。
组/区域索引与预分发在 groups.py；它是输入层工具，不是插件组件。
"""

from .adapters import (
    AudienceResolver,
    BroadcastAdapter,
    EngineEvent,
    InputAdapter,
    direct_event,
    group_resolver,
)
from .groups import Group, GroupRouter
from .input_port import GameInputPort, StateUpdatePort, WorldStatePort

__all__ = [
    "GameInputPort",
    "StateUpdatePort",
    "WorldStatePort",
    "AudienceResolver",
    "InputAdapter",
    "EngineEvent",
    "BroadcastAdapter",
    "direct_event",
    "group_resolver",
    "Group",
    "GroupRouter",
]
