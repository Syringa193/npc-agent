"""角色效果注册表：新增效果类型由插件注册，不修改核心 if/elif。

效果消息本身是中性信封；这里决定 kind 是否被接受、如何写进角色状态。
核心默认不内置任何效果处理器——remember/relationship 等语义由参考插件或
开发者注册；cancel 由参考 influence 插件直接处理（不经注册表）。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from npc_agent.shared.internal_effect import InternalEffect

EffectHandler = Callable[[Any, InternalEffect], tuple[bool, str]]


class EffectRegistry:
    def __init__(self) -> None:
        self._handlers: dict[str, EffectHandler] = {}
        self._descriptions: dict[str, str] = {}

    def register(
        self,
        kind: str,
        handler: EffectHandler,
        description: str = "",
    ) -> Callable[[], None]:
        prev_handler = self._handlers.get(kind)
        prev_desc = self._descriptions.get(kind)
        self._handlers[kind] = handler
        self._descriptions[kind] = description or kind

        def remove() -> None:
            if self._handlers.get(kind) is handler:
                if prev_handler is None:
                    self._handlers.pop(kind, None)
                    self._descriptions.pop(kind, None)
                else:
                    self._handlers[kind] = prev_handler
                    self._descriptions[kind] = prev_desc

        return remove

    def register_kind(self, kind: str, description: str = "") -> None:
        self._descriptions.setdefault(kind, description or kind)

    def kinds(self) -> tuple[str, ...]:
        return tuple(sorted(self._descriptions))

    def apply(self, role: Any, effect: InternalEffect) -> tuple[bool, str]:
        handler = self._handlers.get(effect.kind)
        if handler is None:
            return False, "unknown_kind"
        return handler(role, effect)


def default_effect_registry() -> EffectRegistry:
    """核心默认空注册表；效果语义由插件注册。"""
    return EffectRegistry()
