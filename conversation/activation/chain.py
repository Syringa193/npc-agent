"""激活策略链：按注册快照执行 fail-closed 裁决聚合。

链只负责依次询问策略并合并 ActivationDecision；全局/角色绑定、默认策略和
角色级覆盖由 binding.py 管理。非法返回值、异常或否决都会立即终止。
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from typing import Any

from conversation.types import (
    ActivationContext,
    ActivationDecision,
)

log = logging.getLogger(__name__)


class GateChain:
    """按注册快照执行 fail-closed 闸门链，聚合激活决策与原因。

    否决优先于普通放行；策略必须返回 ActivationDecision，非法返回值与异常
    都视为否决。当前发行不受退订或新增注册影响。
    """

    def __init__(self) -> None:
        """创建空激活链。"""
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

    async def gate(self, payload: ActivationContext) -> ActivationDecision:
        """依次询问策略；否决优先，否则保留带原因的一方。

        使用注册快照避免回调修改链影响当前发行；任一异常或非 ActivationDecision
        返回值立即 fail-closed，其余策略不再有机会把否决结果翻成放行。
        """
        decision = ActivationDecision(True, reason="default")
        for policy in list(self._policies):
            try:
                result = await self._call(policy, payload)
                if not isinstance(result, ActivationDecision):
                    raise TypeError("激活策略必须返回 ActivationDecision")
            except Exception:
                log.exception("激活策略失败 -> fail-closed 否决")
                return ActivationDecision(False, reason="policy_error")
            decision = merge_activation_decision(decision, result)
            if not decision.activate:
                return decision
        return decision

    @staticmethod
    async def _call(policy: Callable, payload: Any) -> Any:
        """调用策略并兼容同步/异步返回值。"""
        result = policy(payload)
        if inspect.isawaitable(result):
            result = await result
        return result


def merge_activation_decision(
    current: ActivationDecision, candidate: ActivationDecision
) -> ActivationDecision:
    """合并两条裁决：否决优先，其次优先保留带原因的一方。"""
    if not candidate.activate:
        return candidate
    if not current.activate:
        return current
    if candidate.reason:
        return candidate
    return current


__all__ = ["GateChain", "merge_activation_decision"]
