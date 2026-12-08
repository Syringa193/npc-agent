"""提交前策略链：在写历史前审查并改写完整 step 产物。

这些是插件点（第二层），不是 role 内部钩子。None 表示显式拒绝；异常或非
PreparedStep 返回值按拒绝处理。
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from typing import Any

from conversation.types import PreparedStep

log = logging.getLogger(__name__)


class PrecommitChain:
    """提交前策略链：依次变换 PreparedStep，任何拒绝都终止提交。

    None 表示显式拒绝；异常或非 PreparedStep 返回值按拒绝处理。策略只能改写
    完整产物，step 身份仍由 Turn 在提交前再次校验。
    """

    def __init__(self) -> None:
        """创建空提交前策略链。"""
        self._policies: list[Callable] = []

    @property
    def count(self) -> int:
        """当前策略数量。"""
        return len(self._policies)

    def register(self, policy: Callable) -> Callable[[], None]:
        """注册一条策略，返回注销函数。"""
        self._policies.append(policy)

        def unregister() -> None:
            """从链中移除该策略。"""
            if policy in self._policies:
                self._policies.remove(policy)

        return unregister

    async def review(self, step: PreparedStep) -> PreparedStep | None:
        """依次审查并变换 step；任一拒绝即终止。

        每个策略接收上一策略的结果；拒绝时不再运行后续策略，也不会进入 Role.apply。
        """
        current = step
        for policy in list(self._policies):
            try:
                result = await self._call(policy, current)
                if result is None:
                    return None
                if not isinstance(result, PreparedStep):
                    raise TypeError("提交前策略必须返回 PreparedStep 或 None")
                current = result
            except Exception:
                log.exception("提交前策略失败（step 拒绝）")
                return None
        return current

    @staticmethod
    async def _call(policy: Callable, payload: Any) -> Any:
        """调用策略并兼容同步/异步返回值。"""
        result = policy(payload)
        if inspect.isawaitable(result):
            result = await result
        return result


__all__ = ["PrecommitChain"]
