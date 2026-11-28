"""只读事件总线：按事件类型或稳定名称订阅与广播。

runtime、插件、接口层与适配器共用；事件是已发生事实，不参与控制。
"""

from __future__ import annotations

from collections.abc import Callable

from conversation.role.hooks.hook_bus import HookBus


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


class EventStreamView:
    """事件流的只读订阅投影，不暴露广播入口。"""

    __slots__ = ("_events",)

    def __init__(self, events: EventStream) -> None:
        """绑定真实事件流。"""
        self._events = events

    def on_event(self, event_cls: type, fn: Callable) -> Callable[[], None]:
        """订阅某个事件类型，返回退订函数。"""
        return self._events.on_event(event_cls, fn)

    def on_observe(self, name: str, fn: Callable) -> Callable[[], None]:
        """按稳定名称订阅事件，返回退订函数。"""
        return self._events.on_observe(name, fn)


__all__ = ["EventStream", "EventStreamView"]
