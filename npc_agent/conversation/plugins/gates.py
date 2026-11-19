"""表层策略链：节点激活与主动发起的闸门。

这些是插件点（第二层），不是 role 内部钩子。核心默认放行；插件注册策略
后按注册顺序裁决，任一否决即关闭（fail-closed）。载荷定义在 types.py。
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)


class GateChain:
    def __init__(self) -> None:
        self._policies: list[Callable] = []

    def register(self, policy: Callable) -> Callable[[], None]:
        self._policies.append(policy)

        def unregister() -> None:
            if policy in self._policies:
                self._policies.remove(policy)

        return unregister

    @property
    def count(self) -> int:
        return len(self._policies)

    async def gate(self, payload: Any) -> bool:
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
