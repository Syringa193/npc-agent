"""Agent 主循环：请求 -> LLM -> 清洗 -> 解析 ->（工具内循环）-> 结果转换。

对标 pi 的 agent-loop：无状态函数，所有状态经参数传入（role 是持久外壳，
RoleRuntime 是本次运行的执行宿主），便于测试与回放。阶段推进写在
role_runtime.phase，事实经类型化事件发出，插件只能在标注的修改点改内容。

工具内循环在“解析成功”之后：模型输出 tool_calls 时，执行工具、把结果
作为 system 消息回填，再请求一次；最多 max_tool_rounds 轮，单次工具有
超时。工具经 RoleAgent 注入的 tool_executor 走 ToolGateway（单路径），
循环不直接接触游戏适配器。

重试/流式属于 provider 层职责，这里保持单次请求语义；整个回合的
timeout_seconds 仍由每次请求的 wait_for 强制执行。
失败一律降级到角色 fallback 台词并发 FallbackUsed 事件。
"""

import asyncio
import json
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from conversation.role.protocols import (
    AgentRolePort,
    AgentTurnHost,
    RoleHooksPort,
)
from conversation.role.provider.base import LLMProvider
from conversation.actions import Action, ActionRegistry, default_action_registry
from conversation.events import EventStream
from conversation.types import (
    Effect,
    EffectRegistry,
    LLMRequest,
    Message,
    RoleResponse,
    ToolCall,
    ToolResult,
    TurnAbortedError,
    TurnPhase,
)
from conversation.role.types import RoleHookContext, ToolCallContext, ToolExchange
from conversation.turn_events import (
    CompensationNeeded,
    FallbackUsed,
    LLMResponseReceived,
    ResponseParsed,
    ToolCompleted,
    ToolInvoked,
    ToolRejected,
)

log = logging.getLogger(__name__)


class ResponseParseError(ValueError):
    """LLM 输出不是合法信封或含未知项；调用方应降级到预制台词。"""


def strip_code_fence(raw: str) -> str:
    """剥掉 markdown 代码围栏（本地小模型常把 JSON 包在 ```json ... ``` 里）。

    这是核心默认清洗，开箱即用；before_parse 钩子仍可在其上做额外转换。
    解析器本体保持 fail-closed，不容忍其它脏格式。
    """
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    return text.strip()


def parse_response(
    raw: str,
    effect_registry: EffectRegistry | None = None,
    action_registry: ActionRegistry | None = None,
) -> RoleResponse:
    """解析 LLM 原始输出；动作与效果字段由各自 codec 解释。"""
    registry = action_registry or default_action_registry()
    try:
        data = json.loads(strip_code_fence(raw))
    except json.JSONDecodeError as e:
        raise ResponseParseError(f"输出不是 JSON: {e}") from e
    if not isinstance(data, dict):
        raise ResponseParseError("输出顶层必须是 JSON 对象")

    say = data.get("say")
    if say is not None and not isinstance(say, str):
        raise ResponseParseError("say 必须是字符串")

    raw_actions = data.get("actions") or []
    if not isinstance(raw_actions, list):
        raise ResponseParseError("actions 必须是数组")

    actions: list[Action] = []
    for item in raw_actions:
        if not isinstance(item, dict) or item.get("type") not in registry:
            raise ResponseParseError(f"未知动作: {item!r}")
        codec = registry.get(item["type"])
        fields = {key: value for key, value in item.items() if key != "type"}
        try:
            actions.append(codec.parse(fields))
        except (TypeError, ValueError) as exc:
            raise ResponseParseError(f"动作字段不匹配: {item!r}") from exc

    raw_effects = data.get("effects") or []
    if not isinstance(raw_effects, list):
        raise ResponseParseError("effects 必须是数组")
    if effect_registry is None:
        if raw_effects:
            raise ResponseParseError("未配置内部效果注册表")
        effects: list[Effect] = []
    else:
        effects = []
        for item in raw_effects:
            if not isinstance(item, dict) or not isinstance(item.get("kind"), str):
                raise ResponseParseError(f"效果必须是带 kind 的对象: {item!r}")
            try:
                effects.append(
                    effect_registry.parse_declarable(item["kind"], item)
                )
            except (TypeError, ValueError) as exc:
                raise ResponseParseError(f"效果字段不匹配: {item!r}") from exc

    raw_tools = data.get("tools") or []
    if not isinstance(raw_tools, list):
        raise ResponseParseError("tools 必须是数组")
    tool_calls: list[ToolCall] = []
    for index, item in enumerate(raw_tools):
        if not isinstance(item, dict):
            raise ResponseParseError(f"工具调用必须是对象: {item!r}")
        name = item.get("name")
        arguments = item.get("arguments") or {}
        if not isinstance(name, str) or not name:
            raise ResponseParseError(f"工具名必须是非空字符串: {item!r}")
        if not isinstance(arguments, dict):
            raise ResponseParseError(f"工具参数必须是对象: {item!r}")
        tool_calls.append(
            ToolCall(
                call_id=str(item.get("call_id") or f"tool:{index}"),
                name=name,
                arguments=arguments,
            )
        )
    return RoleResponse(
        say=say, actions=actions, effects=effects, tool_calls=tool_calls
    )


@dataclass
class AgentLoopResult:
    """一次 agent 循环的产物：解析后的响应 + provider 用量 + 内部耗时。"""

    response: RoleResponse
    usage: dict = field(default_factory=dict)
    timings_ms: dict[str, float] = field(default_factory=dict)
    side_effects: list[ToolCall] = field(default_factory=list)


async def run_agent_loop(
    request: LLMRequest,
    provider: LLMProvider,
    role_hooks: RoleHooksPort,
    events: EventStream,
    role: AgentRolePort,
    role_runtime: AgentTurnHost,
    *,
    hook_context: RoleHookContext,
    tool_executor: Callable[[ToolCall], Awaitable[ToolResult]] | None = None,
    allow_tool: Callable[[str], bool] | None = None,
    max_tool_rounds: int = 0,
    tool_timeout_seconds: float = 10.0,
    effect_registry: EffectRegistry | None = None,
    action_registry: "ActionRegistry | None" = None,
) -> AgentLoopResult:
    """执行请求、解析与工具内循环，直到得到最终响应或降级结果。"""
    role_id = role.card.id
    turn_id = role_runtime.current_token.turn_id if role_runtime.current_token else ""
    messages = list(request.messages)
    usage: dict = {}
    request_total = 0.0
    parse_total = 0.0
    tool_total = 0.0
    rounds = 0
    side_effect_calls: list[ToolCall] = []

    async def check_abort() -> None:
        """检查回合是否已中止；中止前先补偿已发生的工具副作用。"""
        try:
            role_runtime.raise_if_aborted()
        except (TurnAbortedError, asyncio.CancelledError):
            await _compensate_side_effects(
                events, role_id, turn_id, side_effect_calls
            )
            raise

    while True:
        current = LLMRequest(
            messages=list(messages),
            temperature=request.temperature,
            timeout_seconds=request.timeout_seconds,
            tools=request.tools,
        )
        current = await role_hooks.before_llm_request(hook_context, current)
        role_runtime.advance_phase(TurnPhase.REQUESTING_LLM)
        await check_abort()

        request_start = time.perf_counter()
        try:
            if current.timeout_seconds is not None:
                resp = await asyncio.wait_for(
                    provider.complete(current), timeout=current.timeout_seconds
                )
            else:
                resp = await provider.complete(current)
        except asyncio.TimeoutError:
            request_total += (time.perf_counter() - request_start) * 1000
            log.warning("[%s] provider 超时 -> 降级台词", role_id)
            return await _fallback(
                role,
                role_runtime,
                events,
                "provider_timeout",
                _timings(request_total, parse_total, tool_total, rounds),
                side_effect_calls,
            )
        except asyncio.CancelledError:
            await _compensate_side_effects(
                events, role_id, turn_id, side_effect_calls
            )
            raise
        except Exception:
            request_total += (time.perf_counter() - request_start) * 1000
            log.exception("[%s] provider 调用失败 -> 降级台词", role_id)
            return await _fallback(
                role,
                role_runtime,
                events,
                "provider_error",
                _timings(request_total, parse_total, tool_total, rounds),
                side_effect_calls,
            )
        request_total += (time.perf_counter() - request_start) * 1000
        _merge_usage(usage, resp.usage)
        await events.emit(LLMResponseReceived(role_id, resp))
        await check_abort()

        # --- PARSING：清洗原始文本 -> fail-closed 解析 -> 插件改最终结果 ---
        role_runtime.advance_phase(TurnPhase.PARSING)
        parse_start = time.perf_counter()
        raw = await role_hooks.before_parse(hook_context, resp.text)
        try:
            if resp.tool_calls and not raw.strip():
                # 原生 function calling：工具调用在消息字段里，文本为空
                response = RoleResponse(
                    say=None, actions=[], tool_calls=list(resp.tool_calls)
                )
            else:
                response = parse_response(
                    raw, effect_registry, action_registry
                )
                if resp.tool_calls:
                    response.tool_calls.extend(resp.tool_calls)
        except ResponseParseError:
            parse_total += (time.perf_counter() - parse_start) * 1000
            log.warning("[%s] LLM 输出不合法 -> 降级台词: %.100s", role_id, resp.text)
            return await _fallback(
                role,
                role_runtime,
                events,
                "parse_error",
                _timings(request_total, parse_total, tool_total, rounds),
                side_effect_calls,
            )
        response = await role_hooks.after_parse(hook_context, response)
        parse_total += (time.perf_counter() - parse_start) * 1000
        await check_abort()

        if not response.tool_calls:
            await events.emit(ResponseParsed(role_id, response))
            return AgentLoopResult(
                response,
                usage,
                _timings(request_total, parse_total, tool_total, rounds),
                list(side_effect_calls),
            )

        if tool_executor is None or rounds >= max_tool_rounds:
            reason = (
                "tools_not_configured"
                if tool_executor is None
                else "tool_round_limit"
            )
            for call in response.tool_calls:
                await events.emit(ToolRejected(role_id, call, reason, turn_id))
            if response.say:
                response.tool_calls = []
                await events.emit(ResponseParsed(role_id, response))
                return AgentLoopResult(
                    response,
                    usage,
                    _timings(request_total, parse_total, tool_total, rounds),
                    list(side_effect_calls),
                )
            return await _fallback(
                role,
                role_runtime,
                events,
                reason,
                _timings(request_total, parse_total, tool_total, rounds),
                side_effect_calls,
            )

        rounds += 1
        messages.append(_assistant_message(resp.text))
        for call in response.tool_calls:
            await events.emit(ToolInvoked(role_id, call, turn_id))
            tool_start = time.perf_counter()
            gate_ok = await role_hooks.before_tool_call(
                hook_context, ToolCallContext(role_id, call)
            )
            allowed = allow_tool is None or allow_tool(call.name)
            if not gate_ok or not allowed:
                reason = "gate" if not gate_ok else "tool_not_allowed"
                await events.emit(ToolRejected(role_id, call, reason, turn_id))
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
                exchange = await role_hooks.after_tool_call(
                    hook_context, ToolExchange(role_id, call, result)
                )
                if isinstance(exchange, ToolExchange):
                    result = exchange.result
                await events.emit(ToolCompleted(role_id, call, result, turn_id))
                if result.ok and result.side_effect:
                    side_effect_calls.append(call)
            tool_total += (time.perf_counter() - tool_start) * 1000
            content = result.content if result.ok else {"error": result.error}
            messages.append(_tool_message(call, content))
        await check_abort()


def _assistant_message(raw: str) -> Message:
    """把模型原始文本包装成 assistant 消息。"""
    return Message("assistant", raw)


def _tool_message(call: ToolCall, content: object) -> Message:
    """把工具结果序列化成回填给模型的 system 消息。"""
    try:
        body = json.dumps(content, ensure_ascii=False, sort_keys=True)
    except TypeError:
        body = str(content)
    return Message("system", f"[工具结果 {call.name}]\n{body}")


def _merge_usage(total: dict, new: dict) -> None:
    """把一次请求的用量累加进总计；非数值字段直接覆盖。"""
    for key, value in (new or {}).items():
        if isinstance(value, bool):
            total[key] = value
        elif isinstance(value, (int, float)):
            total[key] = total.get(key, 0) + value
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


async def _compensate_side_effects(
    events: EventStream,
    role_id: str,
    turn_id: str,
    calls: list[ToolCall],
    reason: str = "aborted_after_side_effect",
) -> None:
    """回合在带副作用工具之后未正常完成：发补偿事实，游戏/插件订阅补偿。"""
    if not calls:
        return
    await events.emit(
        CompensationNeeded(
            role_id,
            "tool_side_effect",
            turn_id,
            reason,
            {"tools": [c.name for c in calls], "count": len(calls)},
        )
    )


async def _fallback(
    role: AgentRolePort,
    role_runtime: AgentTurnHost,
    events: EventStream,
    reason: str,
    timings_ms: dict[str, float] | None = None,
    side_effect_calls: list[ToolCall] | None = None,
) -> AgentLoopResult:
    """生成 fallback 台词并发出降级事件。"""
    turn_id = role_runtime.current_token.turn_id if role_runtime.current_token else ""
    await _compensate_side_effects(
        events,
        role.card.id,
        turn_id,
        side_effect_calls or [],
        "fallback_after_side_effect",
    )
    lines = role.card.fallback_lines
    # 种子化：同一 (role_id, turn_id) 选同一句，回放确定；不同回合仍有变化
    rng = random.Random(f"{role.card.id}:{turn_id}")
    say = rng.choice(lines) if lines else "……"
    await events.emit(FallbackUsed(role.card.id, reason, say))
    return AgentLoopResult(
        RoleResponse(say=say, actions=[]),
        {},
        dict(timings_ms or {}),
        list(side_effect_calls or []),
    )
