"""角色 Agent：组装并执行一个回合的思考阶段，不负责全局提交与交付。

RoleAgent 属于 role 域：
- 用 context 组装上下文；
- 用 provider / agent loop 调模型与工具；
- 产出 AgentTurnOutcome。

排队、并发许可、历史提交、effects、输出交付由外层 RoleRuntime/OutputGateway
控制。RoleAgent 只负责“怎么想、怎么说”，不反向实现全局调度。
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from conversation.role.protocols import (
    AgentTurnHost,
    RoleHooksPort,
    RoleViewProvider,
)
from conversation.role.agent.agent_loop import run_agent_loop
from conversation.role.context.builder import ContextBuilder
from conversation.role.context.trigger import trigger_text
from conversation.role.provider.base import LLMProvider
from conversation.role.types import AgentTurnOutcome, RoleHookContext
from conversation.events import EventStream
from conversation.types import (
    LLMRequest,
    ToolCall,
    ToolGateway,
    ToolResult,
    ToolSchemaProvider,
    TurnAbortedError,
    TurnPhase,
    TurnToken,
)
from conversation.turn_events import ContextBuilt, TurnStarted

if TYPE_CHECKING:
    from conversation.role.role import Role

log = logging.getLogger(__name__)


class RoleAgent:
    """单个角色回合的执行器：组装上下文、调用模型并返回回合产物。"""

    def __init__(
        self,
        *,
        context_builder: ContextBuilder,
        llm_provider: LLMProvider,
        role_hooks: RoleHooksPort,
        events: EventStream,
        role_view_provider: RoleViewProvider,
        tool_gateway: ToolGateway | None = None,
        tool_schema_provider: ToolSchemaProvider | None = None,
        llm_timeout_seconds: float | None = 20.0,
    ) -> None:
        """保存回合执行所需的里层依赖。"""
        self._context_builder = context_builder
        self._llm_provider = llm_provider
        self._role_hooks = role_hooks
        self._events = events
        self._role_view_provider = role_view_provider
        self._tool_gateway = tool_gateway
        self._tool_schema_provider = tool_schema_provider
        self._llm_timeout_seconds = llm_timeout_seconds

    async def run(
        self,
        role: Role,
        intent_kind: str,
        trigger: dict,
        token: TurnToken,
        role_runtime: AgentTurnHost,
    ) -> AgentTurnOutcome:
        """准备并执行一个回合。激活即必跑：要不要开口在激活前由闸门决定。"""
        role_id = role.card.id
        turn_start = time.perf_counter()

        role_runtime.advance_phase(TurnPhase.BUILDING_CONTEXT)
        await self._events.emit(
            TurnStarted(
                role_id,
                trigger_text(trigger),
                intent_kind,
                token.turn_id,
                token.turn_seq,
            )
        )

        hook_context = RoleHookContext(role_id, token, intent_kind)
        context_build = self._context_builder.build(
            role,
            intent_kind,
            trigger,
            self._role_view_provider(role_id),
        )
        context_build = await self._role_hooks.after_context_build(
            hook_context, context_build
        )
        log.info(
            "[%s] 上下文(%s): %s",
            role_id,
            intent_kind,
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

        context_done = time.perf_counter()
        llm_start = time.perf_counter()
        tool_policy = role.profile.tools
        use_tools = self._tool_gateway is not None
        tool_schemas = None
        if use_tools and self._tool_schema_provider is not None:
            tool_schemas = self._tool_schema_provider.schemas(
                tool_policy.allowed
            ) or None

        async def execute_tool(call: ToolCall) -> ToolResult:
            """执行一次工具调用，并在回合已失效时直接拒绝。"""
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
                tools=tool_schemas,
            ),
            self._llm_provider,
            self._role_hooks,
            self._events,
            role,
            role_runtime,
            hook_context=hook_context,
            tool_executor=execute_tool if use_tools else None,
            allow_tool=tool_policy.allows,
            max_tool_rounds=tool_policy.max_rounds if use_tools else 0,
            tool_timeout_seconds=tool_policy.timeout_seconds,
            effect_registry=role.effects,
            action_registry=role.action_registry,
        )
        llm_done = time.perf_counter()
        response = loop_result.response
        role_runtime.raise_if_token_invalid(token)

        # READY：已生成、未提交。这里丢弃没有游戏副作用。
        role_runtime.advance_phase(TurnPhase.READY)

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

        return AgentTurnOutcome(
            response=response,
            blocks=context_build.blocks,
            metrics=metrics,
            side_effects=loop_result.side_effects,
            spoke=bool(response.say),
        )
