"""接口层：外部边界钩子。

这里只放输入层→对话层、对话层→输出层的干预点；对话层内部的输入/输出
节点不在这里。接口实现（游戏适配）通过输入 middleware/gate 与出站动作闸门控制边界。
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable

from conversation.role.hooks.hook_bus import HookBus
from conversation.types import InboundDrop
from interfaces.types import ActionContext

log = logging.getLogger(__name__)


class BoundaryHooks:
    """输入 middleware 与入站/出站 bool 闸门的边界宿主。

    middleware 按注册快照顺序变换并短路；gate 必须严格返回 bool，None/0/异常
    都 fail-closed，避免插件拼写错误把不可信输入或动作放行。
    """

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
        """按注册快照依次变换外部信号，丢弃决定终止本次输入。

        None 表示不修改，InboundDrop 显式丢弃；异常记录原因后丢弃。当前发行
        不受回调退订或新增 middleware 影响。
        """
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
            if isinstance(result, (bool, int, float, str, bytes, bytearray)):
                log.error(
                    "输入中间件返回了非法替换值: %s",
                    type(result).__name__,
                )
                return InboundDrop(event, "inbound_middleware_invalid")
            if result is not None:
                event = result
        return event

    @staticmethod
    def _adapt_gate(fn: Callable) -> Callable:
        """把边界回调限制为同步或异步 bool 闸门。

        非 bool 结果抛 TypeError，由 HookBus 统一按 fail-closed 否决；不能把
        None/0 等误当成“没有意见”。
        """

        async def invoke(payload: object) -> bool:
            """执行边界回调并拒绝非 bool 结果。"""
            result = fn(payload)
            if inspect.isawaitable(result):
                result = await result
            if not isinstance(result, bool):
                raise TypeError("边界闸门必须返回 bool")
            return result

        return invoke

    def on_event_received(self, fn: Callable) -> Callable[[], None]:
        """注册入站事件闸门，返回退订函数。"""
        return self._bus.on_gate("event_received", self._adapt_gate(fn))

    async def event_received(self, event: object) -> bool:
        """询问入站信号是否允许进入对话层。"""
        return await self._bus.gate("event_received", event)

    def on_before_action_dispatch(self, fn: Callable) -> Callable[[], None]:
        """注册出站动作闸门，返回退订函数。"""
        return self._bus.on_gate("before_action_dispatch", self._adapt_gate(fn))

    async def before_action_dispatch(self, context: ActionContext) -> bool:
        """询问动作是否允许交给游戏执行。"""
        return await self._bus.gate("before_action_dispatch", context)
