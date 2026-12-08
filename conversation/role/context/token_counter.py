"""启发式 token 估算：中文、英文与 emoji 的保守计数。

核心不依赖真实 tokenizer；有 provider usage 时仍以实际值为准。估算只用于
预算与压缩触发，不进入记录事实。
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from functools import lru_cache

from conversation.role.types import Message

_CJK_START = 0x2E80
_CJK_END = 0x9FFF
_EMOJI_START = 0x1F300
_EMOJI_END = 0x1FAFF
_SYMBOL_START = 0x2600
_SYMBOL_END = 0x27BF


@lru_cache(maxsize=256)
def _class_counts(text: str) -> tuple[int, int, int]:
    """统计 CJK、emoji 与其它字符数量；同一文本在多次构建间复用。"""
    cjk = 0
    emoji = 0
    other = 0
    for char in text:
        code = ord(char)
        if (
            _EMOJI_START <= code <= _EMOJI_END
            or _SYMBOL_START <= code <= _SYMBOL_END
        ):
            emoji += 1
        elif _CJK_START <= code <= _CJK_END:
            cjk += 1
        else:
            other += 1
    return cjk, emoji, other


class HeuristicTokenCounter:
    """按字符类型估算 token：中文 0.6、其他 0.3、emoji 2。"""

    def __init__(
        self,
        *,
        cjk_ratio: float = 0.6,
        other_ratio: float = 0.3,
        emoji_tokens: float = 2.0,
    ) -> None:
        """保存三类字符的估算权重。"""
        self._cjk = max(0.0, float(cjk_ratio))
        self._other = max(0.0, float(other_ratio))
        self._emoji = max(0.0, float(emoji_tokens))

    def estimate(self, text: str) -> int:
        """估算一段文本的 token 数，至少为 1。"""
        if not text:
            return 0
        cjk, emoji, other = _class_counts(text)
        total = cjk * self._cjk + emoji * self._emoji + other * self._other
        return max(1, int(math.ceil(total)))

    def estimate_messages(self, messages: Iterable[Message]) -> int:
        """估算消息列表的 token 数，并加固定消息开销。"""
        total = 0
        for message in messages:
            total += self.estimate(message.content) + 4
            if message.tool_calls:
                total += 8 * len(message.tool_calls)
        return total


def truncate_text_to_tokens(
    text: str, max_tokens: int, counter: "HeuristicTokenCounter"
) -> str:
    """按 token 预算截取文本头部；预算非正时返回空串。"""
    if max_tokens <= 0 or not text:
        return ""
    if counter.estimate(text) <= max_tokens:
        return text
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if counter.estimate(text[:middle]) <= max_tokens:
            low = middle
        else:
            high = middle - 1
    return text[:low]


__all__ = ["HeuristicTokenCounter", "truncate_text_to_tokens"]
