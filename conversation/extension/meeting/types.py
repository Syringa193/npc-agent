"""会议扩展的公开合同：请求、限制、行为、快照与观测事件。

这些类型只描述会议协议，核心不解释其字段；frozen 只冻结属性绑定，MeetingAct 的
嵌套 actions 仍必须通过深拷贝隔离，快照和事件发布也不能暴露内部可变对象。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar


class MeetingError(Exception):
    """会议协议错误：携带稳定的机器可读原因。"""

    def __init__(self, reason: str) -> None:
        """保存会议失败原因。"""
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class MeetingLimits:
    """一次会议的资源与终止边界。"""

    max_members: int = 16
    max_rounds: int = 1
    max_acts: int = 64
    timeout_seconds: float = 30.0

    def __post_init__(self) -> None:
        """拒绝零或负的资源边界。"""
        if self.max_members < 1:
            raise ValueError("max_members 必须大于 0")
        if self.max_rounds < 1:
            raise ValueError("max_rounds 必须大于 0")
        if self.max_acts < 1:
            raise ValueError("max_acts 必须大于 0")
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds 必须大于 0")


@dataclass(frozen=True)
class MeetingRequest:
    """创建一场会议的入站请求。"""

    role_ids: tuple[str, ...]
    topic: str
    meeting_id: str = ""
    limits: MeetingLimits | None = None
    priority: int = 0
    policy: str = "default"


@dataclass(frozen=True)
class MeetingTurn:
    """floor 授予的一次发言机会及其受众投影。

    audience 决定哪些成员能收到行为，visible_to 是 audience 的子集；不可见成员
    只能看到匿名事实，不能据此恢复 speaker、台词或动作。
    """

    speaker_id: str
    audience: tuple[str, ...]
    visible_to: tuple[str, ...]


@dataclass(frozen=True)
class MeetingAct:
    """一次已提交的会话行为，可同时包含台词与动作。

    action-only 回合记为 action，不会因 say 为空被误判为沉默；嵌套 actions 是
    可变字典，发布前必须深拷贝，观察者修改不能污染终态记录。
    """

    act_id: str
    meeting_id: str
    turn_id: str
    ordinal: int
    round_no: int
    speaker_id: str
    kind: str
    say: str | None
    audience: tuple[str, ...]
    visible_to: tuple[str, ...]
    actions: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class MeetingSnapshot:
    """会议对外暴露的状态快照。

    acts 与嵌套动作在构造前深拷贝；current_audience/current_visible_to 约束当前
    话轮投影，edges 只描述会话私有图，不泄露全局拓扑。
    """

    meeting_id: str
    topic: str
    members: tuple[str, ...]
    acts: tuple[MeetingAct, ...]
    round_no: int
    attempted: tuple[str, ...]
    requested: tuple[str, ...]
    status: str
    reason: str
    limits: MeetingLimits
    current_speaker: str | None = None
    current_act_id: str = ""
    remaining_seconds: float | None = None
    current_audience: tuple[str, ...] = ()
    current_visible_to: tuple[str, ...] = ()
    edges: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class MeetingDecision:
    """策略可见的不可变会议视图与当前候选。"""

    snapshot: MeetingSnapshot
    candidates: tuple[str, ...] = ()


EligibilityPolicy = Callable[[MeetingDecision, str], bool]
FloorPolicy = Callable[[MeetingDecision, tuple[str, ...]], MeetingTurn | None]
TerminationPolicy = Callable[[MeetingDecision], str | None]


def _default_eligibility(view: MeetingDecision, role_id: str) -> bool:
    """默认允许所有候选角色回应。"""
    return True


def _default_floor(
    view: MeetingDecision, candidates: tuple[str, ...]
) -> MeetingTurn | None:
    """默认选择第一位候选，并向全体成员公开发言。"""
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


@dataclass(frozen=True)
class MeetingStarted:
    """会议已创建并完成成员预约。"""

    name: ClassVar[str] = "meeting_started"
    snapshot: MeetingSnapshot


@dataclass(frozen=True)
class MeetingMemberJoined:
    """外界已允许一个角色加入活动会议。"""

    name: ClassVar[str] = "meeting_member_joined"
    meeting_id: str
    role_id: str


@dataclass(frozen=True)
class MeetingMemberLeft:
    """一个角色已离开活动会议。"""

    name: ClassVar[str] = "meeting_member_left"
    meeting_id: str
    role_id: str
    reason: str


@dataclass(frozen=True)
class MeetingTurnStarted:
    """floor 已授予话轮，角色回合尚未开始。"""

    name: ClassVar[str] = "meeting_turn_started"
    meeting_id: str
    act_id: str
    round_no: int
    speaker_id: str
    audience: tuple[str, ...]
    visible_to: tuple[str, ...]


@dataclass(frozen=True)
class MeetingActCommitted:
    """一个会议行为已提交。"""

    name: ClassVar[str] = "meeting_act_committed"
    act: MeetingAct


@dataclass(frozen=True)
class MeetingFinished:
    """会议进入终态。"""

    name: ClassVar[str] = "meeting_finished"
    snapshot: MeetingSnapshot


@dataclass(frozen=True)
class MeetingEdgeChanged:
    """外界已修改会话私有边。"""

    name: ClassVar[str] = "meeting_edge_changed"
    meeting_id: str
    source_id: str
    target_id: str
    cut: bool
    reason: str
