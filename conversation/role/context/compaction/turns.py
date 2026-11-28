"""按完整对话轮次压缩：只裁剪追加型历史块，保持工具调用与结果同轮。"""

from __future__ import annotations

from dataclasses import replace

from conversation.role.types import Message, StabilityTier

from .common import rebuild, unchanged
from .types import CompactionRequest, CompactionResult

MAX_TURNS_OPTION = "max_turns"


def compact_turns(request: CompactionRequest) -> CompactionResult:
    """保留最近 N 个完整轮次；N 小于等于 0 表示不限制。"""
    keep = max(0, int(request.options.get(MAX_TURNS_OPTION, 20)))
    if keep == 0:
        return unchanged(request, "turns")
    blocks = list(request.build.blocks)
    dropped = 0
    for index, block in enumerate(blocks):
        if block.tier != StabilityTier.APPEND_ONLY:
            continue
        rounds = _split_rounds(block.messages)
        if len(rounds) <= keep:
            continue
        kept = [
            message
            for round_messages in rounds[-keep:]
            for message in round_messages
        ]
        dropped += len(block.messages) - len(kept)
        blocks[index] = replace(block, messages=tuple(kept))
    if dropped == 0:
        return unchanged(request, "turns")
    return rebuild(
        request,
        blocks,
        strategy="turns",
        dropped_messages=dropped,
    )


def _split_rounds(messages: tuple[Message, ...]) -> list[list[Message]]:
    """按 user 边界切轮，assistant/tool 消息跟随当前轮。

    tool 结果必须与其 assistant 调用处于同一轮，避免裁剪时拆散原生工具协议；
    轮首之前的 system 上下文归入第一轮，不单独删除。
    """
    rounds: list[list[Message]] = []
    current: list[Message] = []
    for message in messages:
        if message.role == "user" and current:
            rounds.append(current)
            current = []
        current.append(message)
    if current:
        rounds.append(current)
    return rounds


__all__ = ["MAX_TURNS_OPTION", "compact_turns"]
