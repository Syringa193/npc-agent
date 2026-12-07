"""压缩定义与主实现：请求、输出、策略签名、错误与执行入口。

输入只有历史消息、历史字符预算和策略选项；输出是替换后的历史消息元组。
本模块不读取角色、回合身份或其它上下文层，只负责调用策略并把结果交给
validation 适配与校验。
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from conversation.role.types import Message, RoleError


@dataclass(frozen=True)
class CompactionRequest:
    """交给压缩策略的最小输入：只有历史、历史预算与策略选项。"""

    history: tuple[Message, ...]
    max_chars: int | None = None
    max_tokens: int | None = None
    token_counter: Any = None
    options: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """校验历史消息、字符/token 预算与选项形状。"""
        if not isinstance(self.history, tuple) or any(
            not isinstance(message, Message) for message in self.history
        ):
            raise TypeError("CompactionRequest.history 必须是 Message 元组")
        if self.max_chars is not None and self.max_chars < 0:
            raise ValueError("max_chars 不能为负数")
        if self.max_tokens is not None and self.max_tokens < 0:
            raise ValueError("max_tokens 不能为负数")
        if self.max_tokens is not None and self.token_counter is None:
            raise ValueError("声明 max_tokens 时必须提供 token_counter")
        if not isinstance(self.options, dict):
            raise TypeError("CompactionRequest.options 必须是字典")


CompactedHistory = tuple[Message, ...]
CompactionStrategy = Callable[
    [CompactionRequest], CompactedHistory | Awaitable[CompactedHistory]
]


class ContextCompactionError(RoleError, RuntimeError):
    """压缩策略违反历史合同或无法满足声明预算。"""


async def compact_history(
    request: CompactionRequest, strategy: CompactionStrategy
) -> CompactedHistory:
    """执行压缩策略，并适配、校验其返回的历史。"""
    history = strategy(request)
    if inspect.isawaitable(history):
        history = await history
    # validation 反向 import 本模块的合同类型，延迟导入避免循环依赖。
    from .validation import validate_compaction_result

    return validate_compaction_result(request, history)


__all__ = [
    "CompactedHistory",
    "CompactionRequest",
    "CompactionStrategy",
    "ContextCompactionError",
    "compact_history",
]
