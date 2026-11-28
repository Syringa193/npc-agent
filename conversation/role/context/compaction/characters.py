"""按字符预算压缩：优先从易变尾部整块移除，保留静态锚点，不拆分消息或工具对。"""

from __future__ import annotations

from collections.abc import Sequence

from conversation.role.types import ContextBlock, StabilityTier

from .common import prompt_chars, rebuild, unchanged
from .types import CompactionRequest, CompactionResult


def compact_characters(request: CompactionRequest) -> CompactionResult:
    """在字符预算内从尾部整块移除上下文，尽量保留较旧的稳定信息。

    不拆分块、消息或工具对；最后一个静态块不可删除。若静态锚点与 trigger
    本身超过预算，策略如实返回，再由统一校验器拒绝而非谎报成功。
    """
    limit = request.max_prompt_chars
    if limit is None or prompt_chars(request.build) <= limit:
        return unchanged(request, "characters")
    blocks = list(request.build.blocks)
    dropped = 0
    while (
        blocks
        and _blocks_chars(blocks) + _trigger_chars(request) > limit
    ):
        if len(blocks) == 1 and blocks[0].tier == StabilityTier.STATIC:
            break
        blocks.pop()
        dropped += 1
    return rebuild(
        request,
        blocks,
        strategy="characters",
        dropped_blocks=dropped,
    )


def _blocks_chars(blocks: Sequence[ContextBlock]) -> int:
    """统计保留块字符数。"""
    return sum(block.char_count for block in blocks)


def _trigger_chars(request: CompactionRequest) -> int:
    """统计不可移除的当前 trigger 字符数。"""
    return sum(len(message.content) for message in request.build.trigger)


__all__ = ["compact_characters"]
