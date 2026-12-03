"""角色 agent：组装上下文、调用模型与只读工具，产出跨层回合产物。

RoleAgent 负责 context、provider、agent loop 与指标，返回 AgentTurnOutcome。
模型格式由 ResponseParser 解析，结果由 ResultRouter 分成 RolePatch 与
RuntimeCommands；排队、generation、提交和交付仍由外层 Runtime 控制。
"""

from __future__ import annotations

import copy
import inspect
import logging
import time
from typing import TYPE_CHECKING, Any

from conversation.role.protocols import (
    AgentTurnHost,
    ContextProtocol,
    EventSink,
    ProviderProtocol,
    ResponseParser,
    ResultRouter,
    RoleHooksPort,
    SayDeltaPort,
    StoreProtocol,
    ToolGateway,
)
from conversation.role.types import (
    AgentTurnOutcome,
    AssembledContext,
    ContextBuilt,
    LLMRequest,
    ResultRouteContext,
    RoleHookContext,
    ToolCall,
    ToolPolicy,
    ToolResult,
    TurnAbortedError,
    TurnPhase,
    TurnProduct,
    TurnStarted,
    TurnToken,
    trigger_text,
)

from .agent_loop import run_agent_loop

if TYPE_CHECKING:
    from conversation.role.role import Role

log = logging.getLogger(__name__)


class RoleAgent:
    """单个角色回合的执行器：组装上下文、调用模型并返回回合产物。"""

    def __init__(
        self,
        *,
        context_builder: ContextProtocol,
        llm_provider: ProviderProtocol,
        role_hooks: RoleHooksPort,
        events: EventSink,
        records: StoreProtocol,
        response_parser: ResponseParser,
        result_router: ResultRouter,
        tool_gateway: ToolGateway | None = None,
        llm_timeout_seconds: float | None = None,
    ) -> None:
        """保存回合执行所需的里层依赖。"""
        self._context_builder = context_builder
        self._llm_provider = llm_provider
        self._role_hooks = role_hooks
        self._events = events
        self._records = records
        self._tool_gateway = tool_gateway
        self._llm_timeout_seconds = llm_timeout_seconds
        self._response_parser = response_parser
        self._result_router = result_router

    async def run(
        self,
        role: Role,
        trigger: dict[str, Any],
        token: TurnToken,
        role_runtime: AgentTurnHost,
        message_role: str = "system",
        *,
        history_exclude_seq: int = 0,
        say_stream: SayDeltaPort | None = None,
    ) -> AgentTurnOutcome:
        """完成 BUILD→模型/工具→ResultRouter→READY，返回未提交产物。

        先构建并压缩上下文，再执行上下文 hook 与 generation 校验；解析、路由和
        工具调用都只在本角色回合内准备数据。history_exclude_seq 让本轮历史投影
        跳过触发观察，避免与尾部 trigger 重复。say_stream 只投影提交前的台词
        增量；工具启用时缓冲完整响应，避免工具循环期间的半成品外泄。历史提交、
        effect 投递和输出交付由外层 Turn 执行。
        """
        role_card = role.card
        role_id = role_card.id
        turn_start = time.perf_counter()
        trigger = copy.deepcopy(trigger)

        role_runtime.advance_phase(TurnPhase.BUILDING_CONTEXT)
        await self._events.emit(
            TurnStarted(
                role_id=role_id,
                turn_id=token.turn_id,
                text=trigger_text(trigger),
                turn_seq=token.turn_seq,
            )
        )

        hook_context = RoleHookContext(token)
        assembled_context = self._context_builder.build(
            role,
            trigger,
            message_role,
            history_exclude_seq=history_exclude_seq,
        )
        role_runtime.raise_if_token_invalid(token)
        assembled_context = await self._context_builder.compact(
            assembled_context,
            max_prompt_chars=role.context_policy.max_prompt_chars,
            options=role.context_policy.options,
        )
        assembled_context = await self._role_hooks.after_context_build(
            hook_context, assembled_context
        )
        if not isinstance(assembled_context, AssembledContext):
            raise TypeError("ContextProtocol 必须返回 AssembledContext")
        assembled_context = copy.deepcopy(assembled_context)
        role_runtime.raise_if_token_invalid(token)
        log.info(
            "[%s] 上下文: %s",
            role_id,
            " | ".join(
                f"{b.source}#{b.content_hash}({b.char_count}字)"
                for b in assembled_context.blocks
            ),
        )
        await self._events.emit(
            ContextBuilt(
                role_id,
                blocks=copy.deepcopy(tuple(assembled_context.blocks)),
                message_count=len(assembled_context.messages),
                char_count=sum(b.char_count for b in assembled_context.blocks),
            )
        )
        role_runtime.raise_if_token_invalid(token)

        context_done = time.perf_counter()
        llm_start = time.perf_counter()
        tool_policy: ToolPolicy = role.tool_policy
        tool_schemas = role.tool_schemas()
        use_tools = bool(tool_schemas)

        async def execute_tool(call: ToolCall) -> ToolResult:
            """执行一次只读工具，并在回合失效时直接拒绝。

            令牌校验先于工具调用；gateway 返回 None 视为成功空观察，非法返回
            直接拒绝。改变游戏状态必须走 action，不能借工具执行产生副作用。
            """
            try:
                role_runtime.raise_if_token_invalid(token)
            except TurnAbortedError as exc:
                return ToolResult(call.call_id, False, error=exc.reason)
            if self._tool_gateway is None:
                return ToolResult(
                    call.call_id, False, error="tool_gateway_not_configured"
                )
            result = await self._tool_gateway.execute(call, role_id)
            if result is None:
                return ToolResult(call.call_id, True, content={})
            if not isinstance(result, ToolResult):
                raise TypeError("ToolGateway 必须返回 ToolResult 或 None")
            return result

        loop_result = await run_agent_loop(
            LLMRequest(
                messages=assembled_context.messages,
                timeout_seconds=self._llm_timeout_seconds,
                tools=tool_schemas or None,
            ),
            self._llm_provider,
            self._role_hooks,
            self._events,
            role_card,
            role_runtime,
            records=self._records,
            hook_context=hook_context,
            response_parser=self._response_parser,
            say_stream=say_stream if not use_tools else None,
            tool_executor=execute_tool if use_tools else None,
            allow_tool=tool_policy.allows,
            max_tool_rounds=tool_policy.max_rounds if use_tools else 0,
            max_tool_calls_per_round=tool_policy.max_calls_per_round,
            tool_timeout_seconds=tool_policy.timeout_seconds,
        )
        llm_done = time.perf_counter()
        response = loop_result.response
        role_runtime.raise_if_token_invalid(token)
        route_context = ResultRouteContext(
            token=token,
            trigger=trigger,
            role_view=role.view(),
            assembled_context=assembled_context,
        )
        product = self._result_router.route(route_context, response)
        if inspect.isawaitable(product):
            product = await product
        if not isinstance(product, TurnProduct):
            raise TypeError("ResultRouter 必须返回 TurnProduct")
        role_runtime.raise_if_token_invalid(token)

        role_runtime.advance_phase(TurnPhase.READY)

        timings_ms = {
            "context_ms": round((context_done - turn_start) * 1000, 2),
            "llm_ms": round((llm_done - llm_start) * 1000, 2),
        }
        timings_ms.update(loop_result.timings_ms)
        metrics = {
            **timings_ms,
            "prompt_chars": sum(len(m.content) for m in assembled_context.messages),
            "block_count": len(assembled_context.blocks),
            "usage": loop_result.usage,
        }

        return AgentTurnOutcome(
            product=product,
            model_response=response,
            blocks=assembled_context.blocks,
            metrics=metrics,
        )
