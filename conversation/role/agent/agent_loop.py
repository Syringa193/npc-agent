"""Agent loop 合同与执行：模型请求、格式解析、只读工具循环和降级。

循环本身无状态，角色持久外壳与执行宿主通过参数传入。原生 function calling
使用 assistant tool_calls + tool/tool_call_id 回填；JSON-in-text 的工具声明
只序列化工具调用本身（tools-only 信封），台词与动作已经作为真实 step 输出
提交到历史，transcript 不重复携带。tools 只读，None 结果由 RoleAgent 补为空
观察，状态变更走 actions。

每个模型响应是一个 step：解析后先交给 `on_step` 提交（say/actions/effects/
role_updates），再执行该响应的 tool_calls 或结束循环。因此工具轮的台词与动作
也是真实输出；`StepDecision.STOP` 让宿主在提交后停下（如世界视图过期）。
每次模型请求独立执行 timeout；provider 拥有重试与增量格式，流式细节收在
streaming.py。模型超时、异常或输出不合法时，若已有台词流出则保留为部分 step，
否则降级到角色 fallback 并发 FallbackUsed 事实。
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import random
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace

from conversation.role.protocols import (
    AgentTurnHost,
    EventSink,
    ProviderProtocol,
    ResponseParser,
    RoleHooksPort,
    SayDeltaPort,
    StoreProtocol,
)
from conversation.role.types import (
    FallbackUsed,
    LLMRequest,
    LLMRequestOptions,
    LLMResponse,
    LLMResponseReceived,
    Message,
    ParsedResponse,
    ResponseParseError,
    RoleCard,
    RoleHookContext,
    StepDecision,
    StepMetrics,
    ToolCall,
    ToolCallContext,
    ToolCompleted,
    ToolExchange,
    ToolInvoked,
    ToolLoopState,
    ToolRejected,
    ToolResult,
    TurnPhase,
    to_jsonable,
)

from .streaming import StreamingCompletion
from .tools import (
    assistant_tool_message,
    tool_call_envelope,
    tool_result_message,
)

log = logging.getLogger(__name__)


@dataclass
class AgentLoopResult:
    """一次 agent 循环的产物：模型中间响应、用量、耗时与未提交的 transcript。"""

    response: ParsedResponse
    usage: dict = field(default_factory=dict)
    timings_ms: dict[str, float] = field(default_factory=dict)
    transcript: tuple[Message, ...] = ()
    stopped: bool = False


async def run_agent_loop(
    request: LLMRequest,
    provider: ProviderProtocol,
    role_hooks: RoleHooksPort,
    events: EventSink,
    role_card: RoleCard,
    role_runtime: AgentTurnHost,
    *,
    hook_context: RoleHookContext,
    response_parser: ResponseParser,
    records: StoreProtocol | None = None,
    say_stream: SayDeltaPort | None = None,
    sanitize_response: (
        Callable[[ParsedResponse], ParsedResponse]
        | Callable[[ParsedResponse], Awaitable[ParsedResponse]]
        | None
    ) = None,
    tool_executor: Callable[[ToolCall], Awaitable[ToolResult]] | None = None,
    allow_tool: Callable[[str], bool] | None = None,
    max_tool_rounds: int = 0,
    max_tool_calls_per_round: int = 8,
    tool_timeout_seconds: float = 10.0,
    request_provider: (
        Callable[[list[Message]], Awaitable[LLMRequest]] | None
    ) = None,
    initial_transcript: Sequence[Message] | None = None,
    on_step: (
        Callable[[ParsedResponse, StepMetrics], Awaitable[StepDecision]] | None
    ) = None,
) -> AgentLoopResult:
    """执行模型请求、解析与只读工具循环，直到最终 step 或降级。

    文本 JSON 工具信封与原生 function calling 共用同一循环；每轮工具回填后
    重新请求模型，轮数、单批调用数、单次超时、白名单与闸门共同限制能力。
    `sanitize_response` 在模型解析之后、`after_parse` 之前执行，用于模型
    写入边界过滤；provider/parse 失败返回 fallback，任务取消继续向上传播；
    工具不得产生游戏状态副作用。
    """
    role_id = role_card.id
    turn_id = role_runtime.current_token.turn_id if role_runtime.current_token else ""

    def record(kind: str, data: dict) -> None:
        """在提供记录存储时保存一条执行事实。"""
        if records is not None:
            try:
                records.append(kind, to_jsonable(data))
            except Exception:
                log.exception("[%s] 模型/工具记录失败", role_id)

    transcript: list[Message] = copy.deepcopy(list(initial_transcript or ()))
    if request_provider is None and not initial_transcript:
        transcript = copy.deepcopy(list(request.messages))
    tool_transcript_start = len(transcript)
    request_data = copy.deepcopy(request.data)
    usage: dict = {}
    request_total = 0.0
    parse_total = 0.0
    tool_total = 0.0
    rounds = 0
    current_streaming: StreamingCompletion | None = None

    def drop_committed_transcript() -> None:
        """丢弃已随 step 提交的工具 transcript。

        `on_step` 成功返回时，真实宿主已把之前的工具交换写入历史；
        后续请求会从历史重建这些内容，因此 transcript 只保留尚未落盘的尾段。
        """
        nonlocal tool_transcript_start
        if on_step is None:
            return
        del transcript[tool_transcript_start:]
        tool_transcript_start = len(transcript)

    def finish(
        response: ParsedResponse,
        timings: dict | None = None,
        *,
        stopped: bool = False,
    ) -> AgentLoopResult:
        """组装带 transcript 的循环结果。"""
        return AgentLoopResult(
            response,
            dict(usage),
            dict(timings or _timings(request_total, parse_total, tool_total, rounds)),
            tuple(copy.deepcopy(transcript)),
            stopped,
        )

    async def check_abort() -> None:
        """检查回合是否已中止。"""
        role_runtime.raise_if_aborted()

    async def commit_result(
        result: AgentLoopResult,
        step_metrics: StepMetrics | None = None,
    ) -> AgentLoopResult:
        """提交最终、降级或部分响应；STOP 时把结果标记为停下。"""
        if on_step is None:
            return result
        decision = await on_step(
            copy.deepcopy(result.response),
            step_metrics or StepMetrics(),
        )
        drop_committed_transcript()
        if decision is StepDecision.STOP:
            result.stopped = True
        return result

    async def partial_result(
        reason: str,
        step_metrics: StepMetrics | None = None,
    ) -> AgentLoopResult | None:
        """请求在已投影出台词后中断时，把已说部分作为本回合结果。"""
        text = current_streaming.partial_say if current_streaming else ""
        if not text:
            return None
        record(
            "model_partial",
            {
                "role_id": role_id,
                "turn_id": turn_id,
                "reason": reason,
                "say": text,
            },
        )
        return await commit_result(
            AgentLoopResult(
                ParsedResponse(say=text),
                dict(usage),
                _timings(request_total, parse_total, tool_total, rounds),
                tuple(copy.deepcopy(transcript)),
            ),
            step_metrics,
        )

    async def fallback_result(
        reason: str,
        timings: dict | None = None,
        step_metrics: StepMetrics | None = None,
    ) -> AgentLoopResult:
        """生成降级台词并作为本步提交。"""
        return await commit_result(
            await _fallback(
                role_card,
                role_runtime,
                events,
                reason,
                timings,
                usage=usage,
            ),
            step_metrics,
        )

    while True:
        if request_provider is None:
            current = copy.deepcopy(request)
            current.messages = list(copy.deepcopy(transcript))
        else:
            current = await request_provider(copy.deepcopy(transcript))
            if not isinstance(current, LLMRequest):
                raise TypeError("request_provider 必须返回 LLMRequest")
        current.data = copy.deepcopy(request_data)
        options = await role_hooks.before_llm_request(
            hook_context,
            LLMRequestOptions(
                model=current.model,
                temperature=current.temperature,
                max_tokens=current.max_tokens,
                timeout_seconds=current.timeout_seconds,
                tools=copy.deepcopy(current.tools),
                data=copy.deepcopy(current.data),
            ),
        )
        current = replace(
            current,
            model=options.model,
            temperature=options.temperature,
            max_tokens=options.max_tokens,
            timeout_seconds=options.timeout_seconds,
            tools=copy.deepcopy(options.tools),
            data=copy.deepcopy(options.data),
        )
        request_data = copy.deepcopy(current.data)
        role_runtime.advance_phase(TurnPhase.REQUESTING_LLM)
        await check_abort()
        current_streaming = StreamingCompletion(
            provider, response_parser, say_stream, role_id
        )

        record(
            "model_request",
            {
                "role_id": role_id,
                "turn_id": turn_id,
                "messages": current.messages,
                "model": current.model,
                "temperature": current.temperature,
                "max_tokens": current.max_tokens,
                "tools": copy.deepcopy(current.tools),
                "data": copy.deepcopy(current.data),
            },
        )
        request_start = time.perf_counter()
        use_stream = current_streaming.available
        try:
            if use_stream:
                # 流式预算由 StreamingCompletion 对整条流施加，包含等待模型块
                # 与下游投影耗时；这里不再整体包裹。
                resp = await current_streaming.run(current)
            elif current.timeout_seconds is not None:
                resp = await asyncio.wait_for(
                    provider.complete(current),
                    timeout=current.timeout_seconds,
                )
            else:
                resp = await provider.complete(current)
            if not isinstance(resp, LLMResponse):
                raise TypeError("ProviderProtocol 必须返回 LLMResponse")
        except asyncio.TimeoutError:
            attempt_ms = (time.perf_counter() - request_start) * 1000
            request_total += attempt_ms
            step_metrics = StepMetrics(request_ms=round(attempt_ms, 2))
            record(
                "model_error",
                {
                    "role_id": role_id,
                    "turn_id": turn_id,
                    "reason": "provider_timeout",
                },
            )
            partial = await partial_result("provider_timeout", step_metrics)
            if partial is not None:
                log.warning("[%s] provider 超时 -> 保留已说台词", role_id)
                return partial
            log.warning("[%s] provider 超时 -> 降级台词", role_id)
            return await fallback_result(
                "provider_timeout",
                _timings(request_total, parse_total, tool_total, rounds),
                step_metrics,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            attempt_ms = (time.perf_counter() - request_start) * 1000
            request_total += attempt_ms
            step_metrics = StepMetrics(request_ms=round(attempt_ms, 2))
            record(
                "model_error",
                {
                    "role_id": role_id,
                    "turn_id": turn_id,
                    "reason": "provider_error",
                    "error": str(exc),
                },
            )
            partial = await partial_result("provider_error", step_metrics)
            if partial is not None:
                log.exception("[%s] provider 中断 -> 保留已说台词", role_id)
                return partial
            log.exception("[%s] provider 调用失败 -> 降级台词", role_id)
            return await fallback_result(
                "provider_error",
                _timings(request_total, parse_total, tool_total, rounds),
                step_metrics,
            )
        attempt_ms = (time.perf_counter() - request_start) * 1000
        request_total += attempt_ms
        step_metrics = StepMetrics(
            usage=copy.deepcopy(resp.usage),
            model=resp.model,
            request_ms=round(attempt_ms, 2),
        )
        record(
            "model_response",
            {
                "role_id": role_id,
                "turn_id": turn_id,
                "response": resp,
            },
        )
        merge_usage(usage, resp.usage)
        await events.emit(copy.deepcopy(LLMResponseReceived(role_id, resp)))
        await check_abort()

        role_runtime.advance_phase(TurnPhase.PARSING)
        parse_start = time.perf_counter()
        raw = resp.text
        try:
            response = response_parser.parse(raw, tuple(resp.tool_calls))
        except ResponseParseError:
            parse_ms = (time.perf_counter() - parse_start) * 1000
            parse_total += parse_ms
            step_metrics = replace(step_metrics, parse_ms=round(parse_ms, 2))
            partial = await partial_result("parse_error", step_metrics)
            if partial is not None:
                log.warning(
                    "[%s] LLM 输出不完整 -> 保留已投影台词（%d chars）",
                    role_id,
                    len(resp.text),
                )
                return partial
            log.warning(
                "[%s] LLM 输出不合法 -> 降级台词（%d chars）",
                role_id,
                len(resp.text),
            )
            return await fallback_result(
                "parse_error",
                _timings(request_total, parse_total, tool_total, rounds),
                step_metrics,
            )
        if sanitize_response is not None:
            response = sanitize_response(response)
            if inspect.isawaitable(response):
                response = await response
            if not isinstance(response, ParsedResponse):
                raise TypeError("sanitize_response 必须返回 ParsedResponse")
        response = copy.deepcopy(
            await role_hooks.after_parse(hook_context, response)
        )
        parse_ms = (time.perf_counter() - parse_start) * 1000
        parse_total += parse_ms
        step_metrics = replace(step_metrics, parse_ms=round(parse_ms, 2))
        await check_abort()
        seen_call_ids: set[str] = set()
        for call in response.tool_calls:
            if not isinstance(call, ToolCall) or not call.call_id:
                raise TypeError("after_parse 必须提供带非空 id 的 ToolCall")
            if call.call_id in seen_call_ids:
                raise ValueError(f"after_parse 产生了重复工具调用 id: {call.call_id}")
            seen_call_ids.add(call.call_id)

        # 截断响应的动作/效果/工具参数都可能不完整，整批不执行，只留台词。
        stop_reason = resp.stop_reason or str(
            resp.data.get("finish_reason") or ""
        )
        truncated = stop_reason in {"length", "max_tokens"}
        if truncated:
            for call in response.tool_calls:
                await events.emit(
                    copy.deepcopy(
                        ToolRejected(
                            role_id=role_id,
                            turn_id=turn_id,
                            call=call,
                            reason="stop_length",
                        )
                    )
                )
            if (
                response.tool_calls
                or response.actions
                or response.effects
                or response.role_updates
            ):
                record(
                    "model_error",
                    {
                        "role_id": role_id,
                        "turn_id": turn_id,
                        "reason": "stop_length",
                        "tool_calls": len(response.tool_calls),
                    },
                )
            response.tool_calls = []
            response.actions = []
            response.effects = []
            response.role_updates = []

        if on_step is not None:
            decision = await on_step(
                copy.deepcopy(response), step_metrics
            )
            drop_committed_transcript()
            if decision is StepDecision.STOP:
                return finish(response, stopped=True)

        if not response.tool_calls:
            return finish(response)

        if tool_executor is None or rounds >= max_tool_rounds:
            reason = (
                "tools_not_configured"
                if tool_executor is None
                else "tool_round_limit"
            )
            for call in response.tool_calls:
                await events.emit(
                    copy.deepcopy(
                        ToolRejected(
                            role_id=role_id,
                            turn_id=turn_id,
                            call=call,
                            reason=reason,
                        )
                    )
                )
            if response.say:
                response.tool_calls = []
                return finish(response)
            return await fallback_result(
                reason,
                _timings(request_total, parse_total, tool_total, rounds),
            )

        rounds += 1
        native_transcript = bool(resp.tool_calls)
        # step 的可见内容已提交到历史；原生工具消息只保留调用声明，避免
        # 带文本的 tool_calls 响应把同一句台词在历史与 transcript 中重复两次。
        transcript_text = (
            "" if native_transcript else tool_call_envelope(response)
        )
        transcript.append(
            assistant_tool_message(
                transcript_text,
                tuple(response.tool_calls) if native_transcript else (),
            )
        )
        exchanges: list[ToolExchange] = []
        for index, call in enumerate(response.tool_calls):
            record(
                "tool_call",
                {
                    "role_id": role_id,
                    "turn_id": turn_id,
                    "call": call,
                },
            )
            await events.emit(
                copy.deepcopy(
                    ToolInvoked(
                        role_id=role_id,
                        turn_id=turn_id,
                        call=call,
                    )
                )
            )
            tool_start = time.perf_counter()
            if index >= max_tool_calls_per_round:
                reason = "tool_batch_limit"
                await events.emit(
                    copy.deepcopy(
                        ToolRejected(
                            role_id=role_id,
                            turn_id=turn_id,
                            call=call,
                            reason=reason,
                        )
                    )
                )
                result = ToolResult(call.call_id, False, error=reason)
            else:
                gate_ok = await role_hooks.before_tool_call(
                    hook_context, ToolCallContext(role_id, copy.deepcopy(call))
                )
                allowed = allow_tool is None or allow_tool(call.name)
                if not gate_ok or not allowed:
                    reason = "gate" if not gate_ok else "tool_not_allowed"
                    await events.emit(
                        copy.deepcopy(
                            ToolRejected(
                                role_id=role_id,
                                turn_id=turn_id,
                                call=call,
                                reason=reason,
                            )
                        )
                    )
                    result = ToolResult(call.call_id, False, error=reason)
                else:
                    try:
                        result = await asyncio.wait_for(
                            tool_executor(call), timeout=tool_timeout_seconds
                        )
                    except asyncio.TimeoutError:
                        result = ToolResult(call.call_id, False, error="tool_timeout")
                    except Exception:
                        log.exception("[%s] 工具 %s 执行失败", role_id, call.name)
                        result = ToolResult(call.call_id, False, error="tool_error")
                    if not isinstance(result, ToolResult):
                        result = ToolResult(call.call_id, False, error="invalid_result")
                    elif result.call_id != call.call_id:
                        result = ToolResult(
                            call.call_id, False, error="result_call_id_mismatch"
                        )
                    exchange = copy.deepcopy(
                        await role_hooks.after_tool_call(
                            hook_context, ToolExchange(role_id, call, result)
                        )
                    )
                    if (
                        not isinstance(exchange, ToolExchange)
                        or exchange.call != call
                        or not isinstance(exchange.result, ToolResult)
                        or exchange.result.call_id != call.call_id
                    ):
                        raise TypeError(
                            "after_tool_call 必须保留调用身份和匹配的 ToolResult"
                        )
                    result = exchange.result
                    await events.emit(
                        copy.deepcopy(
                            ToolCompleted(
                                role_id=role_id,
                                turn_id=turn_id,
                                call=call,
                                result=result,
                            )
                        )
                    )
            record(
                "tool_result",
                {
                    "role_id": role_id,
                    "turn_id": turn_id,
                    "call": call,
                    "result": result,
                },
            )
            exchanges.append(ToolExchange(role_id, call, result))
            role_runtime.record_tool_exchange(
                ToolExchange(role_id, call, result)
            )
            tool_total += (time.perf_counter() - tool_start) * 1000
            content = result.content if result.ok else {"error": result.error}
            transcript.append(
                tool_result_message(call, content, native=native_transcript)
            )
        await check_abort()
        if not await role_hooks.tool_loop_continue(
            hook_context, ToolLoopState(response, tuple(exchanges))
        ):
            response.tool_calls = []
            return finish(response)


def merge_usage(total: dict, new: dict) -> None:
    """把一次请求的用量累加进总计；非数值字段直接覆盖。"""
    for key, value in (new or {}).items():
        if isinstance(value, bool):
            total[key] = value
        elif isinstance(value, (int, float)):
            previous = total.get(key, 0)
            total[key] = (
                previous + value
                if isinstance(previous, (int, float)) and not isinstance(previous, bool)
                else value
            )
        else:
            total[key] = value


def _timings(
    request_ms: float, parse_ms: float, tool_ms: float, rounds: int
) -> dict[str, float]:
    """整理请求、解析、工具耗时与工具轮数。"""
    return {
        "request_ms": round(request_ms, 2),
        "parse_ms": round(parse_ms, 2),
        "tool_ms": round(tool_ms, 2),
        "tool_rounds": rounds,
    }


async def _fallback(
    role_card: RoleCard,
    role_runtime: AgentTurnHost,
    events: EventSink,
    reason: str,
    timings_ms: dict[str, float] | None = None,
    *,
    usage: dict | None = None,
) -> AgentLoopResult:
    """生成 fallback 台词并发出降级事件。"""
    turn_id = role_runtime.current_token.turn_id if role_runtime.current_token else ""
    # 固定种子让同一回合的降级台词可复现，便于测试与回放对账。
    rng = random.Random(f"{role_card.id}:{turn_id}")
    say = rng.choice(role_card.fallback_lines) if role_card.fallback_lines else "……"
    await events.emit(FallbackUsed(role_card.id, reason, say))
    return AgentLoopResult(
        ParsedResponse(say=say),
        dict(usage or {}),
        dict(timings_ms or {}),
    )
