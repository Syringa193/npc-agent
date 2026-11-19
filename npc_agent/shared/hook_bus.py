"""通用钩子总线：observe / transform / gate 三种语义。

这是一个底层实现，不再承担“外部/内部”路由。两个钩子层各自持有独立实例：
- interfaces.boundary.BoundaryHooks：输入/输出边界；
- conversation.role.hooks.RoleHooks：角色内部 agent 循环。

conversation.plugins.gates.GateChain 是专用的否决链，语义与 gate 相同，
但保留自己的最小接口，不复用本类。

观测事件走 shared.events.EventStream，不占用干预总线。

语义：
- observe   异常吞掉记日志（fail-open）
- transform 链式执行，返回 None 表示不修改，异常跳过该 handler
- gate      任一 False 即否决；异常视为否决（fail-closed）
执行顺序 = 注册顺序；handler 可同步可异步。
"""

import inspect
import logging
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)


class HookBus:
    def __init__(self) -> None:
        self._observers: dict[str, list[Callable]] = {}
        self._transformers: dict[str, list[Callable]] = {}
        self._gates: dict[str, list[Callable]] = {}

    def on_observe(self, name: str, fn: Callable) -> Callable[[], None]:
        handlers = self._observers.setdefault(name, [])
        handlers.append(fn)
        return self._unsubscriber(handlers, fn)

    def on_event(self, event_cls: type, fn: Callable) -> Callable[[], None]:
        return self.on_observe(event_cls.name, fn)

    def on_transform(self, name: str, fn: Callable) -> Callable[[], None]:
        handlers = self._transformers.setdefault(name, [])
        handlers.append(fn)
        return self._unsubscriber(handlers, fn)

    def on_gate(self, name: str, fn: Callable) -> Callable[[], None]:
        handlers = self._gates.setdefault(name, [])
        handlers.append(fn)
        return self._unsubscriber(handlers, fn)

    @staticmethod
    def _unsubscriber(handlers: list, fn: Callable) -> Callable[[], None]:
        def unsubscribe() -> None:
            if fn in handlers:
                handlers.remove(fn)
        return unsubscribe

    @staticmethod
    async def _call(fn: Callable, payload: Any) -> Any:
        result = fn(payload)
        if inspect.isawaitable(result):
            result = await result
        return result

    async def observe(self, name: str, payload: Any) -> None:
        for fn in self._observers.get(name, []):
            try:
                await self._call(fn, payload)
            except Exception:
                log.exception("观察钩子 %s 失败（已隔离）", name)

    async def emit(self, event: Any) -> None:
        await self.observe(event.name, event)

    async def transform(self, name: str, payload: Any) -> Any:
        for fn in self._transformers.get(name, []):
            try:
                result = await self._call(fn, payload)
                if result is not None:
                    payload = result
            except Exception:
                log.exception("转换钩子 %s 失败（已跳过）", name)
        return payload

    async def gate(self, name: str, payload: Any) -> bool:
        for fn in self._gates.get(name, []):
            try:
                if await self._call(fn, payload) is False:
                    log.info("闸门钩子 %s 否决", name)
                    return False
            except Exception:
                log.exception("闸门钩子 %s 失败 -> fail-closed 否决", name)
                return False
        return True
