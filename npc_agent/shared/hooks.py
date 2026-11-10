"""钩子总线：三类语义，错误策略不同（借鉴 pi 的教训）。

- observe   观察点：异常吞掉记日志，坏插件不能拖垮主流程（fail-open）
- transform 转换点：链式执行，后者看到前者的结果；handler 返回 None 表示不修改，
            返回新对象表示替换；异常则跳过该 handler
- gate      闸门点：任一 handler 返回 False 即否决；异常视为否决
            （fail-closed：闸门坏了就关门）

执行顺序 = 注册顺序（无数值优先级，语义简单可预测）。
handler 可以是同步或异步函数。

事件流：类型化事件（shared/turn.py）经 emit() 走 observe 通道，
on_event(EventClass, fn) 与 on_observe(EventClass.name, fn) 等价。
事件是只读事实；要改内容走 transform/gate 修改点。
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

    def on_observe(self, name: str, fn: Callable) -> None:
        self._observers.setdefault(name, []).append(fn)

    def on_event(self, event_cls: type, fn: Callable) -> None:
        """按事件类型订阅（类型自带稳定 name，避免手写字符串漂移）。"""
        self.on_observe(event_cls.name, fn)

    def on_transform(self, name: str, fn: Callable) -> None:
        self._transformers.setdefault(name, []).append(fn)

    def on_gate(self, name: str, fn: Callable) -> None:
        self._gates.setdefault(name, []).append(fn)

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
        """发一个类型化事件（带 ClassVar name），走 observe 通道。"""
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