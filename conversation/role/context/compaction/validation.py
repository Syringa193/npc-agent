"""压缩结果适配与校验：归一化策略输出并检查历史预算。

策略可以返回元组或列表；这里统一适配为不可变 Message 元组，再确认所有元素
都是 Message 且不超过请求声明的历史字符预算。非历史层不在输入输出范围内。
"""

from __future__ import annotations

import copy

from conversation.role.types import Message

from .compact import (
    CompactedHistory,
    CompactionRequest,
    ContextCompactionError,
)


def validate_compaction_result(
    request: CompactionRequest, history: object
) -> CompactedHistory:
    """把策略输出适配为 Message 元组，并校验历史预算。"""
    if isinstance(history, (tuple, list)):
        adapted = tuple(history)
    else:
        raise ContextCompactionError("compactor 必须返回 Message 元组或列表")
    if any(not isinstance(message, Message) for message in adapted):
        raise ContextCompactionError("compactor 输出必须全部是 Message")
    total = sum(len(message.content) for message in adapted)
    if request.max_chars is not None and total > request.max_chars:
        raise ContextCompactionError(
            f"历史压缩后仍有 {total} 字符，超过预算 {request.max_chars}"
        )
    if request.max_tokens is not None and request.token_counter is not None:
        tokens = request.token_counter.estimate_messages(adapted)
        if tokens > request.max_tokens:
            raise ContextCompactionError(
                f"历史压缩后仍有 {tokens} token，超过预算 {request.max_tokens}"
            )
    return copy.deepcopy(adapted)


__all__ = ["validate_compaction_result"]
