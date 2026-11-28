"""会议候选筛选与 floor 结果校验。

这里只读取快照、调用策略并检查返回的话轮是否合法，不投递 Effect，也不修改
会话状态；具体默认策略函数由 meeting/types.py 提供。
"""

from __future__ import annotations

from conversation.extension.meeting.types import (
    MeetingDecision,
    MeetingError,
    MeetingPolicy,
    MeetingSnapshot,
    MeetingTurn,
)


def eligible_candidates(
    snapshot: MeetingSnapshot, policy: MeetingPolicy
) -> tuple[str, ...]:
    """按本轮未尝试成员计算策略候选。"""
    attempted = set(snapshot.attempted)
    view = MeetingDecision(snapshot)
    return tuple(
        role_id
        for role_id in snapshot.members
        if role_id not in attempted and policy.eligibility(view, role_id)
    )


def validate_turn(
    snapshot: MeetingSnapshot,
    turn: MeetingTurn | None,
    candidates: tuple[str, ...],
) -> MeetingTurn:
    """校验 floor 必须从候选中选择合法的受众投影。"""
    if turn is None:
        raise MeetingError("floor_rejected")
    if turn.speaker_id not in candidates:
        raise MeetingError("invalid_speaker")
    members = set(snapshot.members)
    if not turn.audience or not set(turn.audience) <= members:
        raise MeetingError("invalid_audience")
    if not set(turn.visible_to) <= set(turn.audience):
        raise MeetingError("invalid_visibility")
    if len(set(turn.audience)) != len(turn.audience):
        raise MeetingError("duplicate_audience")
    if len(set(turn.visible_to)) != len(turn.visible_to):
        raise MeetingError("duplicate_visibility")
    return turn
