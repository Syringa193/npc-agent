"""多角色会议扩展的公共合同与 MeetingRuntime 入口。

会议字段只属于本扩展包，核心 conversation 不解释 meeting_id、floor 或 transcript；
对外 frozen DTO 的嵌套动作仍依赖深拷贝隔离，不能把冻结外壳误当成深不可变。
"""

from .meeting_types import (
    MeetingAct,
    MeetingActCommitted,
    MeetingDecision,
    MeetingEdgeChanged,
    MeetingError,
    MeetingFinished,
    MeetingLimits,
    MeetingMemberJoined,
    MeetingMemberLeft,
    MeetingRequest,
    MeetingSnapshot,
    MeetingStarted,
    MeetingTurn,
    MeetingTurnStarted,
)
from .meeting_policy import MeetingPolicy
from .meeting_record import MeetingRecorder
from .meeting_runtime import MeetingRuntime

__all__ = [
    "MeetingAct",
    "MeetingActCommitted",
    "MeetingDecision",
    "MeetingEdgeChanged",
    "MeetingError",
    "MeetingFinished",
    "MeetingLimits",
    "MeetingMemberJoined",
    "MeetingMemberLeft",
    "MeetingPolicy",
    "MeetingRequest",
    "MeetingRecorder",
    "MeetingRuntime",
    "MeetingSnapshot",
    "MeetingStarted",
    "MeetingTurn",
    "MeetingTurnStarted",
]
