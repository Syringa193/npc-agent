"""压缩策略共享的结果构造与字符计量。

重建时保留当前 trigger 和开放 data，按真实消息内容计算前后字数；策略只决定
保留哪些块，统一校验仍由 compaction/types.py 执行。
"""

from __future__ import annotations

import copy

from conversation.role.types import ContextBlock, ContextBuild

from .types import CompactionReport, CompactionRequest, CompactionResult


def prompt_chars(build: ContextBuild) -> int:
    """统计模型消息总字符数。"""
    return sum(len(message.content) for message in build.messages)


def unchanged(request: CompactionRequest, strategy: str) -> CompactionResult:
    """构造未触发压缩的结果。"""
    total = prompt_chars(request.build)
    report = CompactionReport(False, strategy, total, total)
    return CompactionResult(request.build, report)


def rebuild(
    request: CompactionRequest,
    blocks: list[ContextBlock],
    *,
    strategy: str,
    dropped_blocks: int = 0,
    dropped_messages: int = 0,
    summary: str = "",
) -> CompactionResult:
    """从保留块重建消息，并保留当前 trigger、扩展数据与压缩报告。"""
    build = ContextBuild(
        blocks,
        trigger=request.build.trigger,
        data=copy.deepcopy(request.build.data),
    )
    before = prompt_chars(request.build)
    after = prompt_chars(build)
    report = CompactionReport(
        True,
        strategy,
        before,
        after,
        dropped_blocks,
        dropped_messages,
        summary,
    )
    return CompactionResult(build, report)


__all__ = ["prompt_chars", "rebuild", "unchanged"]
