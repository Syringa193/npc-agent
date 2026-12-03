"""会议策略：策略合同与默认实现，以及候选筛选与 floor 结果校验。

MeetingPolicy 组合资格、话轮与提前终止三个可替换策略；默认实现随合同放在这里，
types.py 只保留纯数据合同与事件。本模块只读取快照、调用策略并校验返回话轮，
不投递 Effect，也不修改会话状态。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from conversation.extension.meeting.meeting_types import (
    MeetingDecision,
    MeetingError,
    MeetingSnapshot,
    MeetingTurn,
)

EligibilityPolicy = Callable[[MeetingDecision, str], bool]
FloorPolicy = Callable[[MeetingDecision, tuple[str, ...]], MeetingTurn | None]
TerminationPolicy = Callable[[MeetingDecision], str | None]


def _default_eligibility(view: MeetingDecision, role_id: str) -> bool:
    """默认允许所有候选角色回应。"""
    return True


def _default_floor(
    view: MeetingDecision, candidates: tuple[str, ...]
) -> MeetingTurn | None:
    """默认优先放行被点名的候选，否则选第一位，向全体成员公开发言。"""
    if not candidates:
        return None
    requested = set(view.snapshot.requested)
    speaker = next(
        (role_id for role_id in candidates if role_id in requested),
        candidates[0],
    )
    members = view.snapshot.members
    return MeetingTurn(speaker, members, members)


def _default_termination(view: MeetingDecision) -> str | None:
    """默认不提前终止，由 runtime 执行结构化限制。"""
    return None


@dataclass(frozen=True)
class MeetingPolicy:
    """会议策略组合：资格、话轮与提前终止。"""

    eligibility: EligibilityPolicy = _default_eligibility
    floor: FloorPolicy = _default_floor
    termination: TerminationPolicy = _default_termination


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


__all__ = [
    "EligibilityPolicy",
    "FloorPolicy",
    "MeetingPolicy",
    "TerminationPolicy",
    "eligible_candidates",
    "validate_turn",
]