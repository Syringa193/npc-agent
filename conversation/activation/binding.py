"""激活绑定：全局硬闸门、默认策略与角色级策略的唯一所有者。

ActivationBindings 负责注册、覆盖、回退与最终裁决；RoleActivation 是交给单
个 RoleRuntime 的稳定入口，只把上下文转交给绑定账本。激活语义不进入 runtime。
"""

from __future__ import annotations

from collections.abc import Callable

from conversation.types import (
    ActivationContext,
    ActivationDecision,
    ActivationStrategy,
    merge_activation_decision,
)

from .chain import GateChain


class RoleActivation:
    """单个角色的激活入口；绑定关系与裁决由 ActivationBindings 解释。"""

    __slots__ = ("role_id", "_bindings")

    def __init__(self, role_id: str, bindings: "ActivationBindings") -> None:
        """绑定角色 id 与共享的激活账本。"""
        self.role_id = role_id
        self._bindings = bindings

    async def decide(self, context: ActivationContext) -> ActivationDecision:
        """按当前绑定裁决一次激活。"""
        return await self._bindings.decide(self.role_id, context)

    async def gate(self, context: ActivationContext) -> ActivationDecision:
        """只执行全局硬闸门，不执行角色级策略。"""
        return await self._bindings.gate(context)


class ActivationBindings:
    """全局/默认/角色级激活策略的注册账本与裁决入口。

    全局策略对所有角色生效且作为硬闸门；角色覆盖优先于默认策略。角色裁决
    缓存只在默认或该角色策略变化时失效，RoleRuntime 不需要感知链的替换。
    """

    def __init__(self) -> None:
        """创建空绑定账本。"""
        self._global_gate = GateChain()
        self._default_strategy: ActivationStrategy | None = None
        self._role_strategies: dict[str, ActivationStrategy] = {}
        self._role_gates: dict[str, GateChain] = {}
        self._closed = False

    def for_role(self, role_id: str) -> RoleActivation:
        """返回绑定到角色的稳定激活入口。"""
        if not isinstance(role_id, str) or not role_id:
            raise ValueError("role_id 必须是非空字符串")
        return RoleActivation(role_id, self)

    def register_global_policy(
        self, policy: ActivationStrategy
    ) -> Callable[[], None]:
        """注册全局硬闸门策略，返回注销函数。"""
        if self._closed:
            return lambda: None
        return self._global_gate.register(policy)

    async def gate(self, context: ActivationContext) -> ActivationDecision:
        """只执行全局硬闸门；没有全局策略时默认放行。"""
        if self._global_gate.count == 0:
            return ActivationDecision(True, reason="default")
        return await self._global_gate.gate(context)

    async def decide(
        self, role_id: str, context: ActivationContext
    ) -> ActivationDecision:
        """先执行全局硬闸门，再执行角色级策略并合并结果。"""
        if self._global_gate.count == 0:
            return await self._gate_for(role_id).gate(context)
        global_decision = await self._global_gate.gate(context)
        if not global_decision.activate:
            return global_decision
        role_gate = self._gate_for(role_id)
        if role_gate.count == 0:
            return global_decision
        role_decision = await role_gate.gate(context)
        return merge_activation_decision(global_decision, role_decision)

    def _gate_for(self, role_id: str) -> GateChain:
        """读取或惰性构造角色级策略链。"""
        gate = self._role_gates.get(role_id)
        if gate is not None:
            return gate
        gate = GateChain()
        strategy = self._role_strategies.get(
            role_id, self._default_strategy
        )
        if strategy is not None:
            gate.register(strategy)
        self._role_gates[role_id] = gate
        return gate

    def set_default_strategy(
        self, strategy: ActivationStrategy | None
    ) -> ActivationStrategy | None:
        """设置未覆盖角色使用的默认策略，返回之前的默认策略。"""
        if self._closed:
            return self._default_strategy
        if strategy is not None and not callable(strategy):
            raise TypeError("默认激活策略必须可调用")
        previous = self._default_strategy
        self._default_strategy = strategy
        for role_id in list(self._role_gates):
            if role_id not in self._role_strategies:
                self._role_gates.pop(role_id, None)
        return previous

    def set_role_strategy(
        self, role_id: str, strategy: ActivationStrategy | None
    ) -> ActivationStrategy | None:
        """为角色绑定策略，返回之前的角色级策略。"""
        if self._closed:
            return self._role_strategies.get(role_id)
        if not isinstance(role_id, str) or not role_id:
            raise ValueError("role_id 必须是非空字符串")
        previous = self._role_strategies.get(role_id)
        if strategy is None:
            self.clear_role_strategy(role_id)
            return previous
        if not callable(strategy):
            raise TypeError("角色激活策略必须可调用")
        self._role_strategies[role_id] = strategy
        self._role_gates.pop(role_id, None)
        return previous

    def clear_role_strategy(self, role_id: str) -> None:
        """清除角色级策略覆盖并回退默认。"""
        if self._closed:
            return
        if not isinstance(role_id, str) or not role_id:
            raise ValueError("role_id 必须是非空字符串")
        if self._role_strategies.pop(role_id, None) is not None:
            self._role_gates.pop(role_id, None)

    def clear(self) -> None:
        """清空全局策略、默认策略与全部角色绑定。"""
        self._global_gate = GateChain()
        self._default_strategy = None
        self._role_strategies.clear()
        self._role_gates.clear()

    def close(self) -> None:
        """清空绑定并拒绝后续修改。"""
        self._closed = True
        self.clear()

    @property
    def global_policy_count(self) -> int:
        """全局硬闸门策略数量。"""
        return self._global_gate.count

    @property
    def has_default_strategy(self) -> bool:
        """是否配置了默认激活策略。"""
        return self._default_strategy is not None

    @property
    def role_override_count(self) -> int:
        """显式绑定策略的角色数量。"""
        return len(self._role_strategies)


__all__ = ["ActivationBindings", "RoleActivation"]
