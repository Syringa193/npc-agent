"""通用钩子总线：observe / transform / gate 三种语义。

role 是最内层，通用横切设施也放在这里，由上层反向 import。两个钩子层各自
持有独立实例：
- interfaces.boundary.BoundaryHooks：输入/输出边界；
- conversation.role.hooks.RoleHooks：角色内部 agent 循环。

conversation.plugins.policy_chains.GateChain 是专用的否决链，语义与 gate 相同，
但保留自己的最小接口，不复用本类。

观测事件走 conversation.event_stream.EventStream，不占用干预总线。

语义：
- observe   异常吞掉记日志（fail-open）
- transform 链式执行，返回 None 表示不修改，异常跳过该 handler
- gate      任一 False 即否决；异常视为否决（fail-closed）
执行顺序 = 注册顺序；handler 可同步可异步。
"""

import copy
import inspect
import logging
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)


class HookBus:
    """observe / transform / gate 三语义的通用钩子总线。"""

    def __init__(self) -> None:
        """创建三张独立的处理器表。"""
        self._observers: dict[str, list[Callable]] = {}
        self._transformers: dict[str, list[Callable]] = {}
        self._gates: dict[str, list[Callable]] = {}

    @staticmethod
    def _unsubscriber(handlers: list, fn: Callable) -> Callable[[], None]:
        """生成一个只移除本次注册的退订函数。"""

        def unsubscribe() -> None:
            """从处理器表中移除该函数。"""
            if fn in handlers:
                handlers.remove(fn)

        return unsubscribe

    @staticmethod
    async def _call(fn: Callable, payload: Any) -> Any:
        """调用钩子并兼容同步/异步返回值。"""
        result = fn(payload)
        if inspect.isawaitable(result):
            result = await result
        return result

    def on_observe(self, name: str, fn: Callable) -> Callable[[], None]:
        """注册观察钩子，返回退订函数。"""
        handlers = self._observers.setdefault(name, [])
        handlers.append(fn)
        return self._unsubscriber(handlers, fn)

    async def observe(self, name: str, payload: Any) -> None:
        """依次执行观察钩子；单个失败不影响其余钩子。"""
        for fn in tuple(self._observers.get(name, ())):
            try:
                await self._call(fn, copy.deepcopy(payload))
            except Exception:
                log.exception("观察钩子 %s 失败（已隔离）", name)

    def on_event(self, event_cls: type, fn: Callable) -> Callable[[], None]:
        """按事件类型名注册观察钩子。"""
        return self.on_observe(event_cls.name, fn)

    async def emit(self, event: Any) -> None:
        """按事件的稳定 name 广播观察事件。"""
        await self.observe(event.name, event)

    def on_transform(self, name: str, fn: Callable) -> Callable[[], None]:
        """注册转换钩子，返回退订函数。"""
        handlers = self._transformers.setdefault(name, [])
        handlers.append(fn)
        return self._unsubscriber(handlers, fn)

    async def transform(self, name: str, payload: Any) -> Any:
        """链式转换载荷；返回 None 表示保持当前载荷。"""
        for fn in tuple(self._transformers.get(name, ())):
            try:
                result = await self._call(fn, payload)
                if result is not None:
                    payload = result
            except Exception:
                log.exception("转换钩子 %s 失败（已跳过）", name)
        return payload

    def on_gate(self, name: str, fn: Callable) -> Callable[[], None]:
        """注册闸门钩子，返回退订函数。"""
        handlers = self._gates.setdefault(name, [])
        handlers.append(fn)
        return self._unsubscriber(handlers, fn)

    async def gate(self, name: str, payload: Any) -> bool:
        """依次执行闸门；任一 False 或异常即否决。"""
        for fn in tuple(self._gates.get(name, ())):
            try:
                if await self._call(fn, payload) is False:
                    log.info("闸门钩子 %s 否决", name)
                    return False
            except Exception:
                log.exception("闸门钩子 %s 失败 -> fail-closed 否决", name)
                return False
        return True
