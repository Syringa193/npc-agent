"""接口层插件 API（第一层）：由 Pipeline 持有与管理。

只暴露输入层→对话层、对话层→输出层的边界闸门与只读事件流。表层插件点
（节点/边/调度）与角色内部钩子都不在这里，避免跨层引用。
"""

from __future__ import annotations

from collections.abc import Callable

from npc_agent.interfaces.boundary import BoundaryHooks
from npc_agent.shared.events import EventStream


class InterfaceAPI:
    def __init__(self, *, events: EventStream, boundary: BoundaryHooks) -> None:
        self._events = events
        self._boundary = boundary
        self._subscriptions: list[Callable[[], None]] = []

    def on_event(self, event_cls: type, fn: Callable) -> Callable[[], None]:
        unsub = self._events.on_event(event_cls, fn)
        self._subscriptions.append(unsub)
        return unsub

    def on_observe(self, name: str, fn: Callable) -> Callable[[], None]:
        unsub = self._events.on_observe(name, fn)
        self._subscriptions.append(unsub)
        return unsub

    def on_event_received(self, fn: Callable) -> Callable[[], None]:
        unsub = self._boundary.on_event_received(fn)
        self._subscriptions.append(unsub)
        return unsub

    def on_before_action_dispatch(self, fn: Callable) -> Callable[[], None]:
        unsub = self._boundary.on_before_action_dispatch(fn)
        self._subscriptions.append(unsub)
        return unsub

    def close(self) -> None:
        for unsub in reversed(self._subscriptions):
            unsub()
        self._subscriptions.clear()