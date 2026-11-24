"""只读观测事件流：事实发生后广播，不参与修改与否决。

三层干预点是 BoundaryHooks / 表层策略 / RoleHooks；这里只负责观测。
"""

from __future__ import annotations

from collections.abc import Callable

from conversation.hook_bus import HookBus


class EventStream:
    """只读事件流：按事件类型或稳定名称订阅与广播。"""

    def __init__(self) -> None:
        """创建事件总线。"""
        self._bus = HookBus()

    def on_event(self, event_cls: type, fn: Callable) -> Callable[[], None]:
        """订阅某个事件类型，返回退订函数。"""
        return self._bus.on_event(event_cls, fn)

    def on_observe(self, name: str, fn: Callable) -> Callable[[], None]:
        """按稳定名称订阅事件，返回退订函数。"""
        return self._bus.on_observe(name, fn)

    async def emit(self, event: object) -> None:
        """广播一条已发生的事实。"""
        await self._bus.emit(event)
