"""接口层插件 API（第一层）：由 Pipeline 持有与管理。

只暴露输入层→对话层的 middleware/gate、对话层→输出层的动作闸门与只读事件流。
表层插件点（节点/边/调度）与角色内部钩子都不在这里，避免跨层引用。
"""

from __future__ import annotations

from collections.abc import Callable

from interfaces.boundary import BoundaryHooks
from conversation.event_stream import EventStreamView


class InterfaceAPI:
    """接口层注册面：输入 middleware/gate、动作闸门与只读事件订阅。"""

    def __init__(self, *, events: EventStreamView, boundary: BoundaryHooks) -> None:
        """保存事件流与边界钩子，并初始化订阅账本。"""
        self._events = events
        self._boundary = boundary
        self._subscriptions: list[Callable[[], None]] = []

    def on_event(self, event_cls: type, fn: Callable) -> Callable[[], None]:
        """订阅某个事件类型，返回退订函数。"""
        unsub = self._events.on_event(event_cls, fn)
        self._subscriptions.append(unsub)
        return unsub

    def on_observe(self, name: str, fn: Callable) -> Callable[[], None]:
        """按稳定名称订阅事件，返回退订函数。"""
        unsub = self._events.on_observe(name, fn)
        self._subscriptions.append(unsub)
        return unsub

    def on_inbound_middleware(self, fn: Callable) -> Callable[[], None]:
        """注册外部信号变换/丢弃中间件，返回退订函数。"""
        unsub = self._boundary.on_inbound_middleware(fn)
        self._subscriptions.append(unsub)
        return unsub

    def on_event_received(self, fn: Callable) -> Callable[[], None]:
        """注册入站事件闸门，返回退订函数。"""
        unsub = self._boundary.on_event_received(fn)
        self._subscriptions.append(unsub)
        return unsub

    def on_before_action_dispatch(self, fn: Callable) -> Callable[[], None]:
        """注册出站动作闸门，返回退订函数。"""
        unsub = self._boundary.on_before_action_dispatch(fn)
        self._subscriptions.append(unsub)
        return unsub

    def close(self) -> None:
        """逆序撤销本 API 产生的全部订阅。"""
        for unsub in reversed(self._subscriptions):
            unsub()
        self._subscriptions.clear()
