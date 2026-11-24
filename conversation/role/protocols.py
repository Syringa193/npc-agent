"""role 域叶子协议：只描述最小表面，不依赖任何具体实现。

这些协议让 role 域内部的 context / agent / hooks 与外部宿主（RoleRuntime）
只按能力互相认识，不 import 对方的具体类，避免循环依赖。它们是 role 域
自有协议（不是跨层合同）；跨子域内部枢纽在 conversation/types.py，
跨层合同在 conversation/types.py 与根合同模块（actions/turn_events/events/hook_bus）。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

from conversation.role.types import RoleHookContext, ToolCallContext, ToolExchange
from conversation.types import TurnToken
from conversation.types import TurnPhase

RoleViewProvider = Callable[[str], dict[str, Any] | None]


class ContextRolePort(Protocol):
    """上下文组装需要的只读角色表面。"""

    id: str
    card: Any
    profile: Any
    history: Any
    effects: Any
    action_registry: Any


class RoleCardPort(Protocol):
    """降级路径需要的最小角色卡表面。"""

    id: str
    fallback_lines: tuple[str, ...]


class AgentRolePort(Protocol):
    """agent loop 只需要角色 id 与降级台词。"""

    card: RoleCardPort


class RoleHooksPort(Protocol):
    """agent loop 需要的最小角色钩子表面；实现位于 role/hooks。"""

    async def after_context_build(
        self, context: RoleHookContext, build: Any
    ) -> Any:
        """上下文组装完成后的转换钩子。"""
        ...

    async def before_llm_request(
        self, context: RoleHookContext, request: Any
    ) -> Any:
        """模型请求发出前的转换钩子。"""
        ...

    async def before_parse(self, context: RoleHookContext, raw: str) -> str:
        """原始输出解析前的清洗钩子。"""
        ...

    async def after_parse(
        self, context: RoleHookContext, response: Any
    ) -> Any:
        """响应解析完成后的转换钩子。"""
        ...

    async def before_tool_call(
        self, context: RoleHookContext, call_context: ToolCallContext
    ) -> bool:
        """工具调用前的闸门；False 表示拒绝。"""
        ...

    async def after_tool_call(
        self, context: RoleHookContext, exchange: ToolExchange
    ) -> ToolExchange:
        """工具调用结果返回后的转换钩子。"""
        ...


class AgentTurnHost(Protocol):
    """RoleAgent 执行一个回合所需的最小角色运行时能力。"""

    phase: TurnPhase
    current_token: TurnToken | None

    def advance_phase(self, phase: TurnPhase) -> None:
        """上报本回合的观测相位。"""
        ...

    def raise_if_aborted(self) -> None:
        """若回合已中止则抛出协作中止异常。"""
        ...

    def raise_if_token_invalid(self, token: TurnToken) -> None:
        """若令牌已被新激活取代则抛出失效异常。"""
        ...
