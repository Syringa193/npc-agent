"""具体历史压缩策略：按字符预算或按完整轮次保留。

策略只负责选择保留哪些历史消息；输出适配与预算校验在 validation.py，
执行入口在 compact.py。
"""

from __future__ import annotations

import copy

from conversation.role.types import Message

from .compact import CompactedHistory, CompactionRequest

MAX_TURNS_OPTION = "max_turns"


def _history_chars(history: CompactedHistory) -> int:
    """统计历史消息总字符数。"""
    return sum(len(message.content) for message in history)


def _split_rounds(history: CompactedHistory) -> list[list[Message]]:
    """按 user 边界切轮，assistant/tool 消息跟随当前轮。

    工具调用与结果必须留在同一轮，避免裁剪拆散原生工具协议；轮首之前的
    system/assistant 消息归入第一轮。
    """
    rounds: list[list[Message]] = []
    current: list[Message] = []
    for message in history:
        if message.role == "user" and current:
            rounds.append(current)
            current = []
        current.append(message)
    if current:
        rounds.append(current)
    return rounds


def compact_characters(request: CompactionRequest) -> CompactedHistory:
    """在历史字符预算内保留最近轮次，不拆分工具调用与结果。

    没有预算或已经满足时原样返回；预算不足时可以从最旧轮次一直删到空历史。
    非历史上下文由 builder 单独保证，不进入本策略。
    """
    limit = request.max_chars
    if limit is None or _history_chars(request.history) <= limit:
        return copy.deepcopy(request.history)

    rounds = _split_rounds(request.history)
    total = _history_chars(request.history)
    kept_rounds = list(rounds)
    while kept_rounds and total > limit:
        dropped = kept_rounds.pop(0)
        total -= _history_chars(tuple(dropped))
    kept = tuple(
        message
        for round_messages in kept_rounds
        for message in round_messages
    )
    return copy.deepcopy(kept)


def compact_turns(request: CompactionRequest) -> CompactedHistory:
    """保留最近 N 个完整轮次；N 小于等于 0 表示不限制。"""
    keep = max(0, int(request.options.get(MAX_TURNS_OPTION, 20)))
    if keep == 0:
        return copy.deepcopy(request.history)
    rounds = _split_rounds(request.history)
    if len(rounds) <= keep:
        return copy.deepcopy(request.history)
    kept = tuple(
        message
        for round_messages in rounds[-keep:]
        for message in round_messages
    )
    return copy.deepcopy(kept)


__all__ = ["MAX_TURNS_OPTION", "compact_characters", "compact_turns"]
