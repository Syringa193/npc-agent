"""表层策略链：激活闸门、忙时顶替与提交前审查。

这些是插件点（第二层），不是 role 内部钩子。激活策略必须返回 Activation，
任一否决即关闭（fail-closed）；顶替策略默认 replace；提交前策略可改写
PreparedTurn，返回 None 或异常即拒绝提交。载荷定义在 conversation/types.py。
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from typing import Any

from conversation.types import Activation, PreparedTurn

log = logging.getLogger(__name__)


class GateChain:
    """按注册快照执行 fail-closed 闸门链，只接受显式激活三态。

    NEVER 优先于 FORCE，其次保持 AUTO；非法返回值与异常都视为否决。当前发行
    不受退订或新增注册影响。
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

    async def gate(self, payload: Any) -> Activation:
        """依次询问策略；否决优先，其次强制，默认放行。

        使用注册快照避免回调修改链影响当前发行；任一异常或非 Activation 返回值
        立即 fail-closed，其余策略不再有机会把否决结果翻成放行。
        """
        decision = Activation.AUTO
        for policy in list(self._policies):
            try:
                result = policy(payload)
                if inspect.isawaitable(result):
                    result = await result
                if not isinstance(result, Activation):
                    raise TypeError("激活策略必须返回 Activation")
            except Exception:
                log.exception("表层策略失败 -> fail-closed 否决")
                return Activation.NEVER
            if result is Activation.NEVER:
                return Activation.NEVER
            if result is Activation.FORCE:
                decision = Activation.FORCE
        return decision

    @property
    def count(self) -> int:
        """当前策略数量。"""
        return len(self._policies)


class BusyPolicyChain:
    """忙时准入策略链：返回 replace 建议或由账本持有的 defer。

    策略只读取 BusyContext 并给出建议，不保存触发工作；异常回退核心 replace，
    避免节点因插件故障失去收敛路径。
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

    async def decide(self, payload: Any) -> str:
        """依次询问策略；最先给出 defer 的生效，否则 replace。

        一旦有策略要求 defer 就短路；异常立即回退 replace，不继续询问后续策略。
        """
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

    @property
    def count(self) -> int:
        """当前策略数量。"""
        return len(self._policies)


class PrecommitChain:
    """提交前策略链：依次变换 PreparedTurn，任何拒绝都终止提交。

    None 表示显式拒绝；异常或非 PreparedTurn 返回值按拒绝处理。策略只能改写
    完整产物，回合身份仍由 Turn 在提交前再次校验。
    """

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

    async def review(self, turn: PreparedTurn) -> PreparedTurn | None:
        """依次审查并变换回合；任一拒绝即终止。

        每个策略接收上一策略的结果；拒绝时不再运行后续策略，也不会进入 Role.apply。
        """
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

    @property
    def count(self) -> int:
        """当前策略数量。"""
        return len(self._policies)
