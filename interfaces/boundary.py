"""接口层：外部边界钩子。

这里只放输入层→对话层、对话层→输出层的干预点；对话层内部的输入/输出
节点不在这里。接口实现（游戏适配）通过输入 middleware/gate 与出站动作闸门控制边界。
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable

from conversation.hook_bus import HookBus
from conversation.types import InboundDrop
from interfaces.types import ActionContext

log = logging.getLogger(__name__)


class BoundaryHooks:
    """输入/输出边界的两组闸门。"""

    def __init__(self) -> None:
        """创建边界闸门与输入中间件表。"""
        self._bus = HookBus()
        self._inbound_middlewares: list[Callable] = []

    def on_inbound_middleware(self, fn: Callable) -> Callable[[], None]:
        """注册输入中间件；返回信号表示不修改，InboundDrop 表示丢弃。"""
        self._inbound_middlewares.append(fn)

        def remove() -> None:
            """移除本次输入中间件。"""
            if fn in self._inbound_middlewares:
                self._inbound_middlewares.remove(fn)

        return remove

    async def inbound(self, event: object) -> object | InboundDrop:
        """依次变换外部信号；丢弃决定终止本次输入。"""
        for middleware in list(self._inbound_middlewares):
            try:
                result = middleware(event)
                if inspect.isawaitable(result):
                    result = await result
            except Exception:
                log.exception("输入中间件失败（信号丢弃）")
                return InboundDrop(event, "inbound_middleware_error")
            if isinstance(result, InboundDrop):
                return result
            if result is not None:
                event = result
        return event

    def on_event_received(self, fn: Callable) -> Callable[[], None]:
        """注册入站事件闸门，返回退订函数。"""
        return self._bus.on_gate("event_received", fn)

    async def event_received(self, event: object) -> bool:
        """询问入站信号是否允许进入对话层。"""
        return await self._bus.gate("event_received", event)

    def on_before_action_dispatch(self, fn: Callable) -> Callable[[], None]:
        """注册出站动作闸门，返回退订函数。"""
        return self._bus.on_gate("before_action_dispatch", fn)

    async def before_action_dispatch(self, context: ActionContext) -> bool:
        """询问动作是否允许交给游戏执行。"""
        return await self._bus.gate("before_action_dispatch", context)
