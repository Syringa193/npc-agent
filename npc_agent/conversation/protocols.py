"""对话层跨模块叶子协议：只描述最小表面，不依赖任何具体实现。

这些协议让 context / role / agent_loop / role_runtime 之间只按能力互相认识，
不 import 对方的具体类，避免形成循环依赖。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

from npc_agent.shared.tool_contracts import ToolCallContext, ToolExchange
from npc_agent.shared.turn import TurnPhase, TurnToken

RoleViewProvider = Callable[[str], dict]


class ContextRolePort(Protocol):
    """上下文组装需要的只读角色表面。"""

    card: Any
    profile: Any
    history: Any
    start_mode: Any
    effect_kinds: tuple[str, ...]
    action_registry: Any

    def view(self) -> Any: ...


class RoleCardPort(Protocol):
    id: str
    fallback_lines: list[str]


class AgentRolePort(Protocol):
    """agent_loop 只需要角色 id 与降级台词。"""

    card: RoleCardPort


class RoleHooksPort(Protocol):
    """agent_loop 需要的最小角色钩子表面；实现位于 role/hooks。"""

    async def after_context_build(self, build: Any) -> Any: ...

    async def before_llm_request(self, request: Any) -> Any: ...

    async def before_parse(self, raw: str) -> str: ...

    async def after_parse(self, response: Any) -> Any: ...

    async def before_tool_call(self, context: ToolCallContext) -> bool: ...

    async def after_tool_call(self, exchange: ToolExchange) -> ToolExchange: ...


class TurnHost(Protocol):
    """一个回合执行器需要的最小角色运行时能力。"""

    phase: TurnPhase
    current_token: TurnToken | None

    def mark_speaking(self) -> None: ...

    def raise_if_aborted(self) -> None: ...

    def raise_if_token_invalid(self, token: TurnToken) -> None: ...
