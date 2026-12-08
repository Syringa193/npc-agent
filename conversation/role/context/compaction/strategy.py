"""具体历史压缩策略：按字符预算或按完整轮次保留。

策略只负责选择保留哪些历史消息；输出适配与预算校验在 validation.py，
执行入口在 compact.py。
"""

from __future__ import annotations

import copy

from conversation.role.types import Message

from .compact import CompactedHistory, CompactionRequest

MAX_TURNS_OPTION = "max_turns"


def _round_chars(round_messages: list[Message]) -> int:
    """统计一轮消息的总字符数。"""
    return sum(len(message.content) for message in round_messages)


def _split_rounds(history: CompactedHistory) -> list[list[Message]]:
    """按 user 边界切轮，assistant/tool 消息跟随当前轮。

    工具调用与结果必须留在同一轮，避免裁剪拆散原生工具协议；第一个 user
    之前的 system/assistant 消息归入第一轮，而不是单独成为一轮。
    """
    rounds: list[list[Message]] = []
    current: list[Message] = []
    started = False
    for message in history:
        if message.role == "user" and started:
            rounds.append(current)
            current = []
        current.append(message)
        if message.role == "user":
            started = True
    if current:
        rounds.append(current)
    return rounds


def split_recent_rounds(
    rounds: list[list[Message]],
    budget: int | None,
    measure,
) -> tuple[list[list[Message]], list[list[Message]]]:
    """按预算从最新轮次往前装入；最新一轮永远保留。

    返回 (最近轮次, 更早轮次)，轮内顺序与输入一致。
    """
    if budget is None:
        return list(rounds), []
    recent: list[list[Message]] = []
    used = 0
    for round_messages in reversed(rounds):
        cost = measure(round_messages)
        if recent and used + cost > budget:
            break
        recent.append(round_messages)
        used += cost
    recent.reverse()
    return recent, rounds[: len(rounds) - len(recent)]


def keep_recent_rounds(
    history: CompactedHistory,
    budget: int | None,
    measure,
) -> CompactedHistory:
    """按整轮预算保留最近历史；不拆分工具调用与结果。"""
    if budget is None:
        return copy.deepcopy(history)
    rounds = _split_rounds(history)
    recent, _ = split_recent_rounds(rounds, budget, measure)
    return copy.deepcopy(
        tuple(message for round_messages in recent for message in round_messages)
    )


def compact_characters(request: CompactionRequest) -> CompactedHistory:
    """在历史字符预算内保留最近轮次，不拆分工具调用与结果。

    没有预算或已经满足时原样返回；预算不足时从最旧轮次开始删除，但永远
    保留最新一轮——宁可超预算也不让模型看不到最近一次交换，与 token 路径
    的保底语义一致。非历史上下文由 builder 单独保证，不进入本策略。
    """
    return keep_recent_rounds(request.history, request.max_chars, _round_chars)


def truncate_history_to_tokens(
    history: CompactedHistory,
    max_tokens: int,
    counter,
) -> CompactedHistory:
    """按 token 预算保留最近完整轮次；最新一轮永远保留。"""
    if max_tokens is not None and max_tokens < 0:
        return copy.deepcopy(history)
    return keep_recent_rounds(
        history, max_tokens, counter.estimate_messages
    )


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


__all__ = [
    "MAX_TURNS_OPTION",
    "compact_characters",
    "compact_turns",
    "keep_recent_rounds",
    "split_recent_rounds",
    "truncate_history_to_tokens",
]
