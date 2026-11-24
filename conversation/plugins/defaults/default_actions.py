"""默认动作组件（随框架提供，非核心，可替换）。

核心只提供 Say 与动作注册表；Emote/MoveTo 是示例动作形状，由默认栈通过
install_actions 注册进 ActionRegistry，游戏可以换成自己的动作类型。
"""

from dataclasses import dataclass
from typing import Any

from conversation.actions import DataclassActionCodec


@dataclass(frozen=True)
class Emote:
    """一个具名表情/动作。"""

    name: str


@dataclass(frozen=True)
class MoveTo:
    """移动到某个目标对象附近。"""

    target: str


def install_actions(api: Any) -> None:
    """注册默认动作类型 emote / move_to。"""
    api.register_action("emote", DataclassActionCodec(Emote))
    api.register_action("move_to", DataclassActionCodec(MoveTo))
