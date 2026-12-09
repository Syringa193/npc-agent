"""角色 agent：组装上下文、调用模型与只读工具，产出跨层 step 产物。

RoleAgent 负责 context、provider、agent loop 与指标，返回 AgentTurnOutcome。
模型格式由 ResponseParser 解析，结果由 ResultRouter 分成 RolePatch 与
StepCommands；排队、generation、提交和交付仍由外层 Runtime 控制。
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
    Message,
    ParsedResponse,
    ResultRoutingContext,
    RoleHookContext,
    RoleUpdateRejected,
    RoleWritePolicy,
    StepDecision,
    StepMetrics,
    StepProduct,
    ToolCall,
    ToolResult,
    TurnAbortedError,
    TurnPhase,
    TurnStarted,
    TurnToken,
    trigger_text,
)

from .agent_loop import merge_usage, run_agent_loop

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
        write_policy: RoleWritePolicy | None = None,
    ) -> None:
        """保存回合执行所需的里层依赖。"""
        self._context_builder = context_builder
        self._llm_provider = llm_provider
        self._role_hooks = role_hooks
        self._events = events
        self._records = records
        self._tool_gateway = tool_gateway
        self._llm_timeout_seconds = llm_timeout_seconds
        self._write_policy = write_policy or RoleWritePolicy()
        self._response_parser = response_parser
        self._result_router = result_router

    async def _sanitize_model_response(
        self,
        response: ParsedResponse,
        role_id: str,
        turn_id: str,
    ) -> ParsedResponse:
        """按模型写入边界过滤 role_updates；越界项不进入 ResultRouter。

        被拒字段以 RoleUpdateRejected 发布，宿主可在回执/观测中看到，而不是
        只留一条诊断日志；事件发布失败不能把整轮模型响应变成解析失败。
        """
        accepted, rejected = self._write_policy.filter_model_updates(
            response.role_updates
        )
        if rejected:
            log.warning("模型角色更新越界，已丢弃: %s", ", ".join(rejected))
            try:
                await self._events.emit(
                    RoleUpdateRejected(
                        role_id, turn_id, tuple(rejected)
                    )
                )
            except Exception:
                log.exception("[%s] 角色更新拒绝事件发布失败", role_id)
        if accepted != response.role_updates:
            response.role_updates = accepted
        return response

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

        每次模型请求前都从活角色重建上下文（历史、卡/配置、GameView）与工具
        声明，并把本轮 transcript（工具交换与已流出的台词前缀）追加在后面；
        工具白名单逐调用实时校验，数值预算在单轮工具循环内稳定。最后响应之后
        若版本变化且未超过刷新上限，再请求一轮。已流出的前缀不撤回，续写只追加。
        history_exclude_seq 让历史投影跳过触发观察；历史提交、effect 投递与
        输出交付仍由外层 Turn 执行。
        """
        role_id = role.id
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
        build_state: dict[str, Any] = {
            "assembled": None,
            "trigger": trigger,
            "knowledge_upto": 0,
            "context_ms": 0.0,
            "version": (),
        }

        def host_version() -> tuple:
            """读取宿主当前上下文版本。"""
            return role_runtime.state_version()

        async def build_request(transcript: list[Message]) -> LLMRequest:
            """按当前活视图重建基础上下文并追加本轮 transcript。"""
            refreshed = role_runtime.refresh_trigger()
            trigger_payload = refreshed or trigger
            build_state["trigger"] = trigger_payload
            started = time.perf_counter()
            assembled = self._context_builder.build(
                role,
                trigger_payload,
                message_role,
                history_exclude_seq=history_exclude_seq,
            )
            role_runtime.raise_if_token_invalid(token)
            # 在异步压缩/钩子之前固定上下文实际看到的水位与版本；否则期间到达的
            # 观察会被误当作模型已看过，导致 pending 合并且不刷新。
            build_state["knowledge_upto"] = role.last_seq
            build_state["version"] = host_version()
            live_policy = role.context_policy
            assembled = await self._context_builder.compact(
                assembled,
                max_prompt_chars=live_policy.max_prompt_chars,
                max_prompt_tokens=live_policy.max_prompt_tokens,
                compact_trigger=live_policy.compact_trigger,
                compact_keep_recent=live_policy.compact_keep_recent,
                options=live_policy.options,
            )
            assembled = await self._role_hooks.after_context_build(
                hook_context, assembled
            )
            if not isinstance(assembled, AssembledContext):
                raise TypeError("ContextProtocol 必须返回 AssembledContext")
            assembled = copy.deepcopy(assembled)
            role_runtime.raise_if_token_invalid(token)
            build_state["assembled"] = assembled
            build_state["context_ms"] += (
                time.perf_counter() - started
            ) * 1000
            log.info(
                "[%s] 上下文: %s",
                role_id,
                " | ".join(
                    f"{b.source}#{b.content_hash}({b.char_count}字)"
                    for b in assembled.blocks
                ),
            )
            await self._events.emit(
                ContextBuilt(
                    role_id,
                    blocks=copy.deepcopy(tuple(assembled.blocks)),
                    message_count=len(assembled.messages),
                    char_count=sum(b.char_count for b in assembled.blocks),
                    plan=copy.deepcopy(assembled.plan),
                )
            )
            role_runtime.raise_if_token_invalid(token)
            return LLMRequest(
                messages=list(assembled.messages) + list(transcript),
                timeout_seconds=self._llm_timeout_seconds,
                tools=role.tool_schemas() or None,
            )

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

        llm_start = time.perf_counter()
        transcript: list[Message] = []
        usage: dict[str, Any] = {}
        timings_ms: dict[str, float] = {
            "request_ms": 0.0,
            "parse_ms": 0.0,
            "tool_ms": 0.0,
            "tool_rounds": 0.0,
        }
        response = None
        refresh_rounds = 0
        refresh_needed = False

        async def sanitize_response(
            parsed: ParsedResponse,
        ) -> ParsedResponse:
            """把模型写入边界过滤绑定到当前回合身份。"""
            return await self._sanitize_model_response(
                parsed, role_id, token.turn_id
            )

        async def commit_response(
            parsed: ParsedResponse, step_metrics: StepMetrics
        ) -> StepDecision:
            """路由一个模型响应并交给宿主提交；返回本 Turn 是否继续。"""
            nonlocal refresh_needed
            assembled = build_state["assembled"]
            if assembled is None:
                raise RuntimeError("AgentLoop 响应前缺少上下文")
            route_context = ResultRoutingContext(
                token=token,
                trigger=build_state["trigger"],
                role_view=role.view(),
                assembled_context=assembled,
            )
            product = self._result_router.route(route_context, parsed)
            if inspect.isawaitable(product):
                product = await product
            if not isinstance(product, StepProduct):
                raise TypeError("ResultRouter 必须返回 StepProduct")
            if tuple(host_version()) != tuple(build_state["version"]):
                refresh_needed = True
            accepted = await role_runtime.commit_step(
                product,
                blocks=assembled.blocks,
                context_version=build_state["version"],
                knowledge_upto=build_state["knowledge_upto"],
                metrics=step_metrics.to_dict(),
                has_tools=bool(parsed.tool_calls),
            )
            return (
                StepDecision.CONTINUE
                if accepted
                else StepDecision.STOP
            )

        while True:
            refresh_needed = False
            # 工具声明与白名单每次请求/调用实时读活配置；数值预算在本轮
            # 工具循环内保持稳定，刷新轮重新读取。
            loop_policy = role.tool_policy
            has_tools = bool(role.tool_schemas())
            loop_result = await run_agent_loop(
                LLMRequest(
                    messages=[],
                    timeout_seconds=self._llm_timeout_seconds,
                ),
                self._llm_provider,
                self._role_hooks,
                self._events,
                role.card,
                role_runtime,
                records=self._records,
                hook_context=hook_context,
                response_parser=self._response_parser,
                say_stream=say_stream,
                sanitize_response=sanitize_response,
                tool_executor=execute_tool if has_tools else None,
                allow_tool=lambda name: role.tool_policy.allows(name),
                max_tool_rounds=loop_policy.max_rounds,
                max_tool_calls_per_round=loop_policy.max_calls_per_round,
                tool_timeout_seconds=loop_policy.timeout_seconds,
                request_provider=build_request,
                initial_transcript=transcript,
                on_step=commit_response,
            )
            merge_usage(usage, loop_result.usage)
            for key, value in loop_result.timings_ms.items():
                timings_ms[key] = timings_ms.get(key, 0.0) + float(value)
            response = loop_result.response
            transcript = list(loop_result.transcript)
            if loop_result.stopped:
                if refresh_rounds >= role.context_policy.max_refresh_rounds:
                    raise TurnAbortedError(
                        "世界视图已过期",
                        reason="stale_game_view",
                        phase=TurnPhase.READY,
                    )
                refresh_rounds += 1
                role_runtime.raise_if_token_invalid(token)
                continue
            if (
                not refresh_needed
                or refresh_rounds >= role.context_policy.max_refresh_rounds
            ):
                break
            refresh_rounds += 1
            role_runtime.raise_if_token_invalid(token)

        llm_done = time.perf_counter()
        role_runtime.raise_if_token_invalid(token)
        if response is None:
            raise RuntimeError("AgentLoop 没有返回响应")
        assembled_context = build_state["assembled"]
        role_runtime.advance_phase(TurnPhase.READY)

        timings_ms["context_ms"] = round(build_state["context_ms"], 2)
        timings_ms["llm_ms"] = round((llm_done - llm_start) * 1000, 2)
        counter = getattr(self._context_builder, "token_counter", None)
        prompt_tokens = (
            counter.estimate_messages(assembled_context.messages)
            if counter is not None
            else 0
        )
        metrics = {
            **timings_ms,
            "prompt_chars": sum(
                len(m.content) for m in assembled_context.messages
            ),
            "prompt_tokens": prompt_tokens,
            "block_count": len(assembled_context.blocks),
            "usage": usage,
            "refresh_rounds": refresh_rounds,
        }
        return AgentTurnOutcome(
            model_response=response,
            metrics=metrics,
            knowledge_upto=build_state["knowledge_upto"],
            context_version=build_state["version"],
        )
