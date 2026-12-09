"""Provider 能力适配：把同一份请求收敛到目标 provider 能接受的形式。

能力声明是可选的；没有声明时保持原请求。声明了缺省工具能力时，工具历史会
降级为普通用户占位并移除工具 schema；声明了上下文窗口时，只移除最旧的非系统
消息，系统前缀和最新消息不会被静默丢弃。所有适配都返回新请求，不修改调用方。
"""

from __future__ import annotations

import copy
import json
from collections.abc import Iterable
from dataclasses import replace

from conversation.role.types import (
    HeuristicTokenCounter,
    LLMRequest,
    Message,
    ProviderCapabilities,
    truncate_text_to_tokens,
)

_WINDOW_SAFETY_TOKENS = 32


class ContextWindowExceeded(ValueError):
    """保留系统前缀与最新消息后仍装不进 provider 窗口。"""


def shrink_request_for_context_retry(
    request: LLMRequest,
    capabilities: ProviderCapabilities | None = None,
    *,
    token_counter: HeuristicTokenCounter | None = None,
    keep_ratio: float = 0.8,
) -> LLMRequest | None:
    """构造上下文超长时的一次性重试请求；无法安全裁剪时返回 None。

    只改请求副本：保留系统前缀与完整工具交换，裁掉最旧消息。目标预算优先按
    provider 声明的窗口计算，未声明时按当前消息估算的固定比例收缩。
    """
    messages = list(request.messages)
    if not messages:
        return None
    counter = token_counter or HeuristicTokenCounter()
    total = counter.estimate_messages(messages)
    if total <= 0:
        return None
    ratio = min(0.95, max(0.1, float(keep_ratio)))
    reserve = max(0, request.max_tokens or 0)
    window = capabilities.context_window if capabilities is not None else None
    if window is not None and window > reserve:
        budget = int(
            (window - reserve - _WINDOW_SAFETY_TOKENS) * ratio
        )
    else:
        budget = int(total * ratio)
    budget = max(1, min(budget, total - 1))
    context_window = (
        window
        if window is not None
        else budget + reserve + _WINDOW_SAFETY_TOKENS
    )
    try:
        fitted = _fit_messages(
            messages, budget, counter, context_window
        )
    except ContextWindowExceeded:
        return None
    if fitted == messages:
        return None
    return replace(copy.deepcopy(request), messages=fitted)


def prepare_request(
    request: LLMRequest,
    capabilities: ProviderCapabilities | None,
    *,
    token_counter: HeuristicTokenCounter | None = None,
) -> LLMRequest:
    """按 provider 能力裁剪请求；能力未知时原样返回独立副本。"""
    prepared = copy.deepcopy(request)
    if capabilities is None:
        return prepared
    if not capabilities.supports("tool_use"):
        prepared.messages = _without_tool_use(prepared.messages)
        prepared.tools = None
    if capabilities.context_window is not None:
        prepared = _fit_to_window(
            prepared,
            capabilities.context_window,
            token_counter or HeuristicTokenCounter(),
        )
    return prepared


def _without_tool_use(messages: Iterable[Message]) -> list[Message]:
    """把工具调用与工具结果降级为普通文本消息，保留可见内容。"""
    converted: list[Message] = []
    for message in messages:
        if message.role == "tool":
            label = (
                f"[工具结果 {message.tool_call_id}]"
                if message.tool_call_id
                else "[工具结果]"
            )
            content = f"{label}\n{message.content}" if message.content else label
            converted.append(Message("user", content))
            continue
        if message.tool_calls:
            if message.content:
                converted.append(
                    replace(message, tool_calls=(), tool_call_id=None)
                )
            else:
                # 原生 transcript 的 assistant 工具消息文本为空；降级时保留
                # 调用名与参数，模型才知道工具结果对应什么问题。
                calls = "; ".join(
                    f"{call.name}({json.dumps(call.arguments, ensure_ascii=False, sort_keys=True, default=str)})"
                    for call in message.tool_calls
                )
                converted.append(Message("assistant", f"[调用工具 {calls}]"))
            continue
        if message.tool_call_id is not None:
            converted.append(replace(message, tool_call_id=None))
            continue
        converted.append(message)
    return converted


def _fit_to_window(
    request: LLMRequest,
    context_window: int,
    token_counter: HeuristicTokenCounter,
) -> LLMRequest:
    """按窗口预算裁掉最旧的非系统消息；无法装入时抛出明确错误。"""
    reserved = max(0, request.max_tokens or 0)
    budget = context_window - reserved - _WINDOW_SAFETY_TOKENS
    if budget <= 0:
        raise ContextWindowExceeded(
            f"上下文窗口 {context_window} 无法容纳输出预算 {reserved}"
        )
    if token_counter.estimate_messages(request.messages) <= budget:
        return request
    messages = _fit_messages(
        request.messages, budget, token_counter, context_window
    )
    return replace(request, messages=messages)


def _fit_messages(
    messages: list[Message],
    budget: int,
    token_counter: HeuristicTokenCounter,
    context_window: int,
) -> list[Message]:
    """保留前导系统消息，并按完整工具交换单元从新到旧装入预算。"""
    prefix_end = 0
    while prefix_end < len(messages) and messages[prefix_end].role == "system":
        prefix_end += 1
    prefix = messages[:prefix_end]
    tail = messages[prefix_end:]
    used = token_counter.estimate_messages(prefix)
    if used > budget:
        raise ContextWindowExceeded(
            f"系统消息已占用 {used} tokens，超过窗口 {context_window}"
        )
    if not tail:
        return prefix
    units = _message_units(tail, context_window)
    kept: list[list[Message]] = []
    for unit in reversed(units):
        cost = sum(
            _message_tokens(message, token_counter) for message in unit
        )
        if used + cost <= budget:
            kept.append(unit)
            used += cost
            continue
        if not kept and len(unit) == 1 and not unit[0].tool_calls:
            kept.append(
                [
                    _truncate_last(
                        unit[0],
                        budget - used,
                        token_counter,
                        context_window,
                    )
                ]
            )
            used = budget
        break
    if not kept:
        raise ContextWindowExceeded(f"无法装入 provider 上下文窗口 {context_window}")
    return prefix + [
        message for unit in reversed(kept) for message in unit
    ]


def _message_units(
    messages: list[Message], context_window: int
) -> list[list[Message]]:
    """把消息切成不可拆单元；孤立工具消息与不完整调用会被丢弃。

    带 tool_calls 的 assistant 必须与其全部工具结果一起保留，否则 OpenAI
    兼容 provider 会拒绝请求。尾部仍未收齐结果的调用没有合法发送形式，直接
    报错；中间的不完整调用及其结果会被移除。
    """
    units: list[list[Message]] = []
    index = 0
    while index < len(messages):
        message = messages[index]
        if message.role == "tool":
            index += 1
            continue
        if not message.tool_calls:
            units.append([message])
            index += 1
            continue
        pending = {call.call_id for call in message.tool_calls}
        results: list[Message] = []
        cursor = index + 1
        while (
            cursor < len(messages)
            and messages[cursor].role == "tool"
        ):
            result = messages[cursor]
            if result.tool_call_id in pending:
                pending.discard(result.tool_call_id)
                results.append(result)
            cursor += 1
        if pending:
            if cursor >= len(messages):
                raise ContextWindowExceeded(
                    f"最新工具调用缺少结果，无法装入窗口 {context_window}"
                )
            index = cursor
            continue
        units.append([message, *results])
        index = cursor
    if not units:
        raise ContextWindowExceeded(
            f"没有可装入 provider 上下文窗口 {context_window} 的消息"
        )
    return units


def _truncate_last(
    message: Message,
    remaining: int,
    token_counter: HeuristicTokenCounter,
    context_window: int,
) -> Message:
    """最后一条消息仍超预算时只截短文本；带工具调用的消息直接拒绝。"""
    if message.tool_calls or remaining <= 4:
        raise ContextWindowExceeded(
            f"最新消息无法装入 provider 上下文窗口 {context_window}"
        )
    content = truncate_text_to_tokens(
        message.content, remaining - 4, token_counter
    )
    if message.content and not content:
        raise ContextWindowExceeded(
            f"最新消息无法装入 provider 上下文窗口 {context_window}"
        )
    return replace(message, content=content)


def _message_tokens(
    message: Message, token_counter: HeuristicTokenCounter
) -> int:
    """估算单条消息的 token 开销，复用上下文构建器的口径。"""
    return token_counter.estimate_messages([message])


__all__ = [
    "ContextWindowExceeded",
    "prepare_request",
    "shrink_request_for_context_retry",
]
