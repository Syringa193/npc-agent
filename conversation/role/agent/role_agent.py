"""角色 agent：组装上下文、调用模型与只读工具，产出跨层回合产物。

RoleAgent 负责 context、provider、agent loop 与指标，返回 AgentTurnOutcome。
模型格式由 ResponseParse 解析，结果由 ResultRouter 分成 RolePatch 与
RuntimeCommands；排队、generation、提交和交付仍由外层 Runtime 控制。
"""

from __future__ import annotations

import copy
import inspect
import json
import logging
import time
from typing import TYPE_CHECKING, Any

from conversation.role.agent.agent_loop import run_agent_loop
from conversation.role.agent.response_parse import DefaultResponseParse
from conversation.role.agent.result_router import DefaultResultRouter
from conversation.role.protocols import (
    AgentTurnHost,
    ContextPipeline,
    EventSink,
    GameViewProvider,
    LLMProvider,
    ResponseParse,
    ResultRouter,
    RoleHooksPort,
    ToolGateway,
    ToolSchemaProvider,
)
from conversation.role.types import (
    AgentTurnOutcome,
    ContextBuild,
    ContextBuilt,
    GameView,
    LLMRequest,
    RecordStore,
    ResultRouteContext,
    RoleHookContext,
    ToolCall,
    ToolPolicy,
    ToolResult,
    TurnAbortedError,
    TurnPhase,
    TurnStarted,
    TurnToken,
    TurnProduct,
)

if TYPE_CHECKING:
    from conversation.role.role import Role

log = logging.getLogger(__name__)


class RoleAgent:
    """单个角色回合的执行器：组装上下文、调用模型并返回回合产物。"""

    def __init__(
        self,
        *,
        context_builder: ContextPipeline,
        llm_provider: LLMProvider,
        role_hooks: RoleHooksPort,
        events: EventSink,
        records: RecordStore,
        game_view_provider: GameViewProvider,
        tool_gateway: ToolGateway | None = None,
        tool_schema_provider: ToolSchemaProvider | None = None,
        llm_timeout_seconds: float | None = None,
        response_parse: ResponseParse | None = None,
        result_router: ResultRouter | None = None,
    ) -> None:
        """保存回合执行所需的里层依赖。"""
        self._context_builder = context_builder
        self._llm_provider = llm_provider
        self._role_hooks = role_hooks
        self._events = events
        self._records = records
        self._game_view_provider = game_view_provider
        self._tool_gateway = tool_gateway
        self._tool_schema_provider = tool_schema_provider
        self._llm_timeout_seconds = llm_timeout_seconds
        self._response_parse = response_parse or DefaultResponseParse()
        self._result_router = result_router or DefaultResultRouter()

    async def run(
        self,
        role: Role,
        trigger: dict[str, Any],
        token: TurnToken,
        role_runtime: AgentTurnHost,
        message_role: str = "system",
    ) -> AgentTurnOutcome:
        """完成 BUILD→模型/工具→ResultRouter→READY，返回未提交产物。

        先构建并压缩上下文，再执行上下文 hook 与 generation 校验；解析、路由和
        工具调用都只在本角色回合内准备数据。历史提交、effect 投递和输出交付由
        外层 Turn 执行。
        """
        role_id = role.card.id
        turn_start = time.perf_counter()
        trigger = copy.deepcopy(trigger)

        role_runtime.advance_phase(TurnPhase.BUILDING_CONTEXT)
        await self._events.emit(
            TurnStarted(
                role_id=role_id,
                turn_id=token.turn_id,
                text=self._trigger_text(trigger),
                turn_seq=token.turn_seq,
            )
        )

        hook_context = RoleHookContext(token)
        game_view = copy.deepcopy(self._game_view_provider(role_id))
        if game_view is not None:
            if not isinstance(game_view, GameView):
                raise TypeError("GameViewProvider 必须返回 GameView 或 None")
            if game_view.role_id != role_id:
                raise ValueError("GameView.role_id 与当前角色不匹配")
        context_build = self._context_builder.build(
            role,
            trigger,
            game_view,
            message_role,
        )
        role_runtime.raise_if_token_invalid(token)
        context_build = await self._context_builder.compact(
            context_build,
            role_id=role_id,
            turn_id=token.turn_id,
            history_count=len(role.history_snapshot()),
            max_prompt_chars=role.context_policy.max_prompt_chars,
            options=role.context_policy.options,
        )
        context_build = await self._role_hooks.after_context_build(
            hook_context, context_build
        )
        if not isinstance(context_build, ContextBuild):
            raise TypeError("ContextPipeline 必须返回 ContextBuild")
        context_build = copy.deepcopy(context_build)
        role_runtime.raise_if_token_invalid(token)
        log.info(
            "[%s] 上下文: %s",
            role_id,
            " | ".join(
                f"{b.source}#{b.content_hash}({b.char_count}字)"
                for b in context_build.blocks
            ),
        )
        await self._events.emit(
            ContextBuilt(
                role_id,
                blocks=copy.deepcopy(tuple(context_build.blocks)),
                message_count=len(context_build.messages),
                char_count=sum(b.char_count for b in context_build.blocks),
            )
        )
        role_runtime.raise_if_token_invalid(token)

        context_done = time.perf_counter()
        llm_start = time.perf_counter()
        tool_policy: ToolPolicy = role.tool_policy
        use_tools = self._tool_gateway is not None
        tool_schemas = None
        if use_tools and self._tool_schema_provider is not None:
            tool_schemas = self._tool_schema_provider.schemas(
                tool_policy.allowed
            ) or None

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

        parser = self._response_parse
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
            records=self._records,
            hook_context=hook_context,
            response_parse=parser,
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
            game_view=game_view,
            context_build=context_build,
            data=dict(context_build.data),
        )
        router = self._result_router
        product = router.route(route_context, response)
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
            "prompt_chars": sum(len(m.content) for m in context_build.messages),
            "block_count": len(context_build.blocks),
            "usage": loop_result.usage,
        }

        return AgentTurnOutcome(
            product=product,
            model_response=response,
            blocks=context_build.blocks,
            metrics=metrics,
        )

    @staticmethod
    def _trigger_text(payload: dict[str, Any]) -> str:
        """优先渲染默认 text/goal 字段，其余开放字段序列化为 JSON。"""
        for key in ("text", "goal"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
