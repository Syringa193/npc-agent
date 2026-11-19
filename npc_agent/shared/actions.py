"""出站中性动作：角色响应经过解析后，输出层只认识这些语义动作。

动作保持在语义层（"走到玩家面前"），寻路/动画等引擎细节由输出层负责。
ActionRegistry 是 LLM 可输出动作的事实源，提示词格式由它生成；它是实例级
注册表（由 Pipeline 创建注入），不再是进程全局可变字典，多实例互不污染。
Say 来自响应的 say 字段，不属于动作注册表。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Say:
    text: str


@dataclass(frozen=True)
class Emote:
    name: str


@dataclass(frozen=True)
class MoveTo:
    target: str


Action = Say | Emote | MoveTo

# 核心默认不内置任何游戏动作；Say 由响应 say 字段单独承载。
# Emote/MoveTo 是参考动作类型，由 demo/装配方按需注册进 ActionRegistry。
DEFAULT_ACTION_TYPES: dict[str, type] = {}


class ActionRegistry:
    """可注册的动作表：插件 register(name, cls)，解析器与提示词共用这张表。"""

    def __init__(self, types: dict[str, type] | None = None) -> None:
        self._types: dict[str, type] = dict(
            DEFAULT_ACTION_TYPES if types is None else types
        )

    def register(self, name: str, action_cls: type) -> "Callable[[], None]":
        previous = self._types.get(name)
        self._types[name] = action_cls

        def remove() -> None:
            if self._types.get(name) is action_cls:
                if previous is None:
                    self._types.pop(name, None)
                else:
                    self._types[name] = previous

        return remove

    def __contains__(self, name: object) -> bool:
        return name in self._types

    def get(self, name: str) -> type | None:
        return self._types.get(name)

    def items(self):
        return self._types.items()

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._types))


def default_action_registry() -> ActionRegistry:
    return ActionRegistry()