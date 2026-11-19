"""角色 Agent：组装并执行一个回合，不负责全局提交与交付。

RoleAgent 属于 role 域：
- 用 context 组装上下文；
- 用 provider / agent_loop 调模型与工具；
- 产出 RoleTurnOutcome。

排队、并发许可、历史提交、effects、输出交付由外层 RoleRuntime/OutputGateway
控制。RoleAgent 只负责“怎么想、怎么说”，不反向实现全局调度。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable

from npc_agent.conversation.protocols import (
    RoleHooksPort,
    RoleViewProvider,
    TurnHost,
)
from npc_agent.conversation.role.agent_loop import run_agent_loop
from npc_agent.conversation.role.context.builder import ContextBuilder
from npc_agent.conversation.role.provider.base import LLMProvider
from npc_agent.shared.context_block import ContextBlock
from npc_agent.shared.events import EventStream
from npc_agent.shared.intent import TurnIntent
from npc_agent.shared.llm_messages import LLMRequest
from npc_agent.shared.response import RoleResponse
from npc_agent.shared.tool_contracts import ToolCall, ToolGateway, ToolResult
from npc_agent.shared.turn import (
    ContextBuilt,
    TurnAbortedError,
    TurnPhase,
    TurnStarted,
    TurnToken,
)

if TYPE_CHECKING:
    from npc_agent.conversation.role.role import Role

log = logging.getLogger(__name__)


@dataclass
class RoleTurnOutcome:
    """RoleAgent 的产物；提交与交付由 RoleRuntime/OutputGateway 完成。"""

    response: RoleResponse
    blocks: list[ContextBlock]
    metrics: dict = field(default_factory=dict)
    spoke: bool = True


class RoleAgent:
    def __init__(
        self,
        *,
        context_builder: ContextBuilder,
        llm_provider: LLMProvider,
        role_hooks: RoleHooksPort,
        events: EventStream,
        role_view_provider: RoleViewProvider,
        tool_gateway: ToolGateway | None = None,
        llm_timeout_seconds: float | None = 20.0,
    ) -> None:
        self._context_builder = context_builder
        self._llm_provider = llm_provider
        self._role_hooks = role_hooks
        self._events = events
        self._role_view_provider = role_view_provider
        self._tool_gateway = tool_gateway
        self._llm_timeout_seconds = llm_timeout_seconds

    async def run(
        self,
        role: Role,
        intent: TurnIntent,
        token: TurnToken,
        role_runtime: TurnHost,
        *,
        on_admitted: Callable[[], None] | None = None,
    ) -> RoleTurnOutcome:
        """准备并执行一个回合。激活即必跑：要不要开口在激活前由闸门决定。"""
        role_id = role.card.id
        trigger_text = (
            intent.trigger.description if intent.trigger else (intent.goal or "")
        )
        turn_start = time.perf_counter()

        role_runtime.phase = TurnPhase.BUILDING_CONTEXT
        role_runtime.mark_speaking()
        await self._events.emit(
            TurnStarted(role_id, trigger_text, intent.kind, token.turn_id)
        )

        context_build = self._context_builder.build(
            role, intent, self._role_view_provider(role_id)
        )
        context_build = await self._role_hooks.after_context_build(context_build)
        log.info(
            "[%s] 上下文(%s): %s",
            role_id,
            intent.kind,
            " | ".join(
                f"{b.source}#{b.content_hash}({b.char_count}字)"
                for b in context_build.blocks
            ),
        )
        await self._events.emit(
            ContextBuilt(
                role_id,
                blocks=tuple(context_build.blocks),
                message_count=len(context_build.messages),
                char_count=sum(b.char_count for b in context_build.blocks),
            )
        )
        role_runtime.raise_if_token_invalid(token)

        if on_admitted is not None:
            on_admitted()

        context_done = time.perf_counter()
        llm_start = time.perf_counter()
        tool_policy = role.profile.tools
        use_tools = self._tool_gateway is not None

        async def execute_tool(call: ToolCall) -> ToolResult:
            try:
                role_runtime.raise_if_token_invalid(token)
            except TurnAbortedError as exc:
                return ToolResult(call.call_id, False, error=exc.reason)
            if self._tool_gateway is None:
                return ToolResult(
                    call.call_id, False, error="tool_gateway_not_configured"
                )
            return await self._tool_gateway.execute(call, role_id)

        loop_result = await run_agent_loop(
            LLMRequest(
                messages=context_build.messages,
                timeout_seconds=self._llm_timeout_seconds,
            ),
            self._llm_provider,
            self._role_hooks,
            self._events,
            role,
            role_runtime,
            tool_executor=execute_tool if use_tools else None,
            allow_tool=tool_policy.allows,
            max_tool_rounds=tool_policy.max_rounds if use_tools else 0,
            tool_timeout_seconds=tool_policy.timeout_seconds,
            effect_kinds=role.effect_kinds,
            action_registry=role.action_registry,
        )
        llm_done = time.perf_counter()
        response = loop_result.response
        role_runtime.raise_if_token_invalid(token)

        # READY：已生成、未提交。这里丢弃没有游戏副作用。
        role_runtime.phase = TurnPhase.READY

        timings_ms = {
            "context_ms": round((context_done - turn_start) * 1000, 2),
            "llm_ms": round((llm_done - llm_start) * 1000, 2),
        }
        timings_ms.update(loop_result.timings_ms)
        prompt_chars = sum(len(m.content) for m in context_build.messages)
        metrics = {
            **timings_ms,
            "prompt_chars": prompt_chars,
            "block_count": len(context_build.blocks),
            "usage": loop_result.usage,
        }

        return RoleTurnOutcome(
            response=response,
            blocks=context_build.blocks,
            metrics=metrics,
            spoke=bool(response.say),
        )
