"""表层策略链：激活/发起闸门、忙时顶替与提交前审查。

这些是插件点（第二层），不是 role 内部钩子。闸门默认放行，任一策略否决
即关闭（fail-closed）；顶替策略默认 replace；提交前策略可改写 PreparedTurn，
返回 None 或异常即拒绝提交。载荷定义在 types.py。
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from typing import Any

from conversation.types import PreparedTurn

log = logging.getLogger(__name__)


class GateChain:
    """按注册顺序执行策略的 fail-closed 闸门链。"""

    def __init__(self) -> None:
        """创建空策略链。"""
        self._policies: list[Callable] = []

    def register(self, policy: Callable) -> Callable[[], None]:
        """注册一条策略，返回注销函数。"""
        self._policies.append(policy)

        def unregister() -> None:
            """从链中移除该策略。"""
            if policy in self._policies:
                self._policies.remove(policy)

        return unregister

    @property
    def count(self) -> int:
        """当前策略数量。"""
        return len(self._policies)

    async def gate(self, payload: Any) -> bool:
        """依次询问策略；任一 False 或异常即拒绝。"""
        for policy in list(self._policies):
            try:
                result = policy(payload)
                if inspect.isawaitable(result):
                    result = await result
            except Exception:
                log.exception("表层策略失败 -> fail-closed 否决")
                return False
            if result is False:
                return False
        return True


class ReplacePolicyChain:
    """忙时顶替策略链：决定 replace（默认）还是 defer。

    策略接收 ReplaceContext，返回 "replace" / "defer"（其它值按 replace 处理）。
    策略异常时回退到核心默认 replace，保证节点不会卡死。
    """

    def __init__(self) -> None:
        """创建空策略链。"""
        self._policies: list[Callable] = []

    def register(self, policy: Callable) -> Callable[[], None]:
        """注册一条策略，返回注销函数。"""
        self._policies.append(policy)

        def unregister() -> None:
            """从链中移除该策略。"""
            if policy in self._policies:
                self._policies.remove(policy)

        return unregister

    @property
    def count(self) -> int:
        """当前策略数量。"""
        return len(self._policies)

    async def decide(self, payload: Any) -> str:
        """依次询问策略；最先给出 defer 的生效，否则 replace。"""
        for policy in list(self._policies):
            try:
                result = policy(payload)
                if inspect.isawaitable(result):
                    result = await result
            except Exception:
                log.exception("顶替策略失败 -> 回退 replace")
                return "replace"
            if result == "defer":
                return "defer"
        return "replace"


class PrecommitChain:
    """提交前策略链：允许改写回合，None 或异常表示拒绝。"""

    def __init__(self) -> None:
        """创建空策略链。"""
        self._policies: list[Callable] = []

    def register(self, policy: Callable) -> Callable[[], None]:
        """注册提交前策略，返回注销函数。"""
        self._policies.append(policy)

        def unregister() -> None:
            """从链中移除该策略。"""
            if policy in self._policies:
                self._policies.remove(policy)

        return unregister

    @property
    def count(self) -> int:
        """当前策略数量。"""
        return len(self._policies)

    async def review(self, turn: PreparedTurn) -> PreparedTurn | None:
        """依次审查并变换回合；任一拒绝即终止。"""
        current = turn
        for policy in list(self._policies):
            try:
                result = policy(current)
                if inspect.isawaitable(result):
                    result = await result
                if result is None:
                    return None
                if not isinstance(result, PreparedTurn):
                    raise TypeError("提交前策略必须返回 PreparedTurn 或 None")
                current = result
            except Exception:
                log.exception("提交前策略失败（回合拒绝）")
                return None
        return current
