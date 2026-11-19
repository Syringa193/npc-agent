"""只读观测事件流：事实发生后广播，不参与修改与否决。

三层干预点是 BoundaryHooks / 表层策略 / RoleHooks；这里只负责观测。
"""

from __future__ import annotations

from collections.abc import Callable

from npc_agent.shared.hook_bus import HookBus


class EventStream:
    def __init__(self) -> None:
        self._bus = HookBus()

    def on_event(self, event_cls: type, fn: Callable) -> Callable[[], None]:
        return self._bus.on_event(event_cls, fn)

    def on_observe(self, name: str, fn: Callable) -> Callable[[], None]:
        return self._bus.on_observe(name, fn)

    async def emit(self, event: object) -> None:
        await self._bus.emit(event)
