"""Agent loop 合同与执行：模型请求、格式解析、只读工具循环和降级。

循环本身无状态，角色持久外壳与执行宿主通过参数传入。原生 function calling
使用 assistant tool_calls + tool/tool_call_id 回填；JSON-in-text 保留文本工具
信封。tools 只读，None 结果由 RoleAgent 补为空观察，状态变更走 actions。

每次模型请求独立执行 timeout；provider 重试和流式属于 provider 层。模型
超时、异常或输出不合法时降级到角色 fallback，并发 FallbackUsed 事实。
"""

import asyncio
import copy
import json
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace

from conversation.role.recording import to_jsonable
from conversation.role.agent.response_parse import MODEL_OUTPUT_VERSION
from conversation.role.protocols import (
    AgentRolePort,
    AgentTurnHost,
    EventSink,
    LLMProvider,
    ResponseParse,
    RoleHooksPort,
)
from conversation.role.types import (
    FallbackUsed,
    LLMRequest,
    LLMRequestOptions,
    LLMResponse,
    LLMResponseReceived,
    Message,
    ModelResponse,
    RecordStore,
    ResponseParseError,
    RoleHookContext,
    ToolCall,
    ToolCallContext,
    ToolCompleted,
    ToolExchange,
    ToolInvoked,
    ToolLoopState,
    ToolRejected,
    ToolResult,
    TurnPhase,
)

log = logging.getLogger(__name__)


@dataclass
class AgentLoopResult:
    """一次 agent 循环的产物：模型中间响应、provider 用量与内部耗时。"""

    response: ModelResponse
    usage: dict = field(default_factory=dict)
    timings_ms: dict[str, float] = field(default_factory=dict)


async def run_agent_loop(
    request: LLMRequest,
    provider: LLMProvider,
    role_hooks: RoleHooksPort,
    events: EventSink,
    role: AgentRolePort,
    role_runtime: AgentTurnHost,
    *,
    records: RecordStore | None = None,
    hook_context: RoleHookContext,
    response_parse: ResponseParse,
    tool_executor: Callable[[ToolCall], Awaitable[ToolResult]] | None = None,
    allow_tool: Callable[[str], bool] | None = None,
    max_tool_rounds: int = 0,
    max_tool_calls_per_round: int = 8,
    tool_timeout_seconds: float = 10.0,
) -> AgentLoopResult:
    """执行模型请求、解析与只读工具循环，直到最终响应或降级。

    文本 JSON 工具信封与原生 function calling 共用同一循环；每轮工具回填后
    重新请求模型，轮数、单批调用数、单次超时、白名单与闸门共同限制能力。
    provider/parse 失败返回 fallback，任务取消继续向上传播；工具不得产生游戏
    状态副作用。
    """
    role_id = role.card.id
    turn_id = role_runtime.current_token.turn_id if role_runtime.current_token else ""

    def record(kind: str, data: dict) -> None:
        """在提供记录存储时保存一条执行事实。"""
        if records is not None:
            try:
                records.append(kind, to_jsonable(data))
            except Exception:
                log.exception("[%s] 模型/工具记录失败", role_id)

    messages = copy.deepcopy(request.messages)
    request_data = copy.deepcopy(request.data)
    usage: dict = {}
    request_total = 0.0
    parse_total = 0.0
    tool_total = 0.0
    rounds = 0

    async def check_abort() -> None:
        """检查回合是否已中止。"""
        role_runtime.raise_if_aborted()

    while True:
        current = LLMRequest(
            messages=copy.deepcopy(messages),
            model=request.model,
            temperature=request.temperature,
            max_tokens=request.max_tokens,
            timeout_seconds=request.timeout_seconds,
            tools=copy.deepcopy(request.tools),
            data=copy.deepcopy(request_data),
        )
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
        try:
            if current.timeout_seconds is not None:
                resp = await asyncio.wait_for(
                    provider.complete(current), timeout=current.timeout_seconds
                )
            else:
                resp = await provider.complete(current)
            if not isinstance(resp, LLMResponse):
                raise TypeError("LLMProvider 必须返回 LLMResponse")
        except asyncio.TimeoutError:
            request_total += (time.perf_counter() - request_start) * 1000
            record(
                "model_error",
                {
                    "role_id": role_id,
                    "turn_id": turn_id,
                    "reason": "provider_timeout",
                },
            )
            log.warning("[%s] provider 超时 -> 降级台词", role_id)
            return await _fallback(
                role,
                role_runtime,
                events,
                "provider_timeout",
                _timings(request_total, parse_total, tool_total, rounds),
                usage=usage,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            request_total += (time.perf_counter() - request_start) * 1000
            record(
                "model_error",
                {
                    "role_id": role_id,
                    "turn_id": turn_id,
                    "reason": "provider_error",
                    "error": str(exc),
                },
            )
            log.exception("[%s] provider 调用失败 -> 降级台词", role_id)
            return await _fallback(
                role,
                role_runtime,
                events,
                "provider_error",
                _timings(request_total, parse_total, tool_total, rounds),
                usage=usage,
            )
        request_total += (time.perf_counter() - request_start) * 1000
        record(
            "model_response",
            {
                "role_id": role_id,
                "turn_id": turn_id,
                "response": resp,
            },
        )
        _merge_usage(usage, resp.usage)
        await events.emit(copy.deepcopy(LLMResponseReceived(role_id, resp)))
        await check_abort()

        role_runtime.advance_phase(TurnPhase.PARSING)
        parse_start = time.perf_counter()
        raw = resp.text
        try:
            response = response_parse.parse(raw, tuple(resp.tool_calls))
        except ResponseParseError:
            parse_total += (time.perf_counter() - parse_start) * 1000
            log.warning(
                "[%s] LLM 输出不合法 -> 降级台词: %.100s",
                role_id,
                resp.text,
            )
            return await _fallback(
                role,
                role_runtime,
                events,
                "parse_error",
                _timings(request_total, parse_total, tool_total, rounds),
                usage=usage,
            )
        response = copy.deepcopy(
            await role_hooks.after_parse(hook_context, response)
        )
        parse_total += (time.perf_counter() - parse_start) * 1000
        await check_abort()
        seen_call_ids: set[str] = set()
        for call in response.tool_calls:
            if not isinstance(call, ToolCall) or not call.call_id:
                raise TypeError("after_parse 必须提供带非空 id 的 ToolCall")
            if call.call_id in seen_call_ids:
                raise ValueError(f"after_parse 产生了重复工具调用 id: {call.call_id}")
            seen_call_ids.add(call.call_id)

        if not response.tool_calls:
            return AgentLoopResult(
                response,
                usage,
                _timings(request_total, parse_total, tool_total, rounds),
            )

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
                return AgentLoopResult(
                    response,
                    usage,
                    _timings(request_total, parse_total, tool_total, rounds),
                )
            return await _fallback(
                role,
                role_runtime,
                events,
                reason,
                _timings(request_total, parse_total, tool_total, rounds),
                usage=usage,
            )

        rounds += 1
        native_transcript = bool(resp.tool_calls)
        transcript_text = (
            resp.text
            if native_transcript
            else _text_tool_envelope(response)
        )
        messages.append(
            _assistant_message(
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
                    hook_context, ToolCallContext(role_id, call)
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
            tool_total += (time.perf_counter() - tool_start) * 1000
            content = result.content if result.ok else {"error": result.error}
            messages.append(
                _tool_message(call, content, native=native_transcript)
            )
        await check_abort()
        if not await role_hooks.tool_loop_continue(
            hook_context, ToolLoopState(response, tuple(exchanges))
        ):
            response.tool_calls = []
            return AgentLoopResult(
                response,
                usage,
                _timings(request_total, parse_total, tool_total, rounds),
            )


def _text_tool_envelope(response: ModelResponse) -> str:
    """按变换后的响应重建文本工具信封，保证声明与实际执行一致。"""
    payload = {
        **response.data,
        "version": MODEL_OUTPUT_VERSION,
        "say": response.say,
        "actions": response.actions,
        "effects": response.effects,
        "role_updates": [
            {"kind": update.kind, "data": update.data}
            for update in response.role_updates
        ],
        "tools": [
            {
                "call_id": call.call_id,
                "name": call.name,
                "arguments": call.arguments,
            }
            for call in response.tool_calls
        ],
    }
    return json.dumps(payload, ensure_ascii=False)


def _assistant_message(raw: str, tool_calls: tuple[ToolCall, ...]) -> Message:
    """包装 assistant 文本，并在原生工具协议下保留调用声明。"""
    return Message("assistant", raw, tool_calls=tool_calls)


def _tool_message(call: ToolCall, content: object, *, native: bool) -> Message:
    """把只读工具结果序列化为原生 tool 消息或文本工具结果消息。"""
    try:
        body = json.dumps(content, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        body = str(content)
    if native:
        return Message("tool", body, tool_call_id=call.call_id)
    return Message("system", f"[工具结果 {call.name}]\n{body}")


def _merge_usage(total: dict, new: dict) -> None:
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
    role: AgentRolePort,
    role_runtime: AgentTurnHost,
    events: EventSink,
    reason: str,
    timings_ms: dict[str, float] | None = None,
    *,
    usage: dict | None = None,
) -> AgentLoopResult:
    """生成 fallback 台词并发出降级事件。"""
    turn_id = role_runtime.current_token.turn_id if role_runtime.current_token else ""
    lines = role.card.fallback_lines
    rng = random.Random(f"{role.card.id}:{turn_id}")
    say = rng.choice(lines) if lines else "……"
    await events.emit(FallbackUsed(role.card.id, reason, say))
    return AgentLoopResult(
        ModelResponse(say=say),
        dict(usage or {}),
        dict(timings_ms or {}),
    )
