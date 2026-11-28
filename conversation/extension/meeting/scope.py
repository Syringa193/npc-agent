"""会议扩展的私有可变状态；对外只返回不可变快照。"""

from __future__ import annotations

import asyncio
import copy
import time
from dataclasses import dataclass, field
from typing import Any

from conversation.extension.meeting.types import (
    MeetingAct,
    MeetingLimits,
    MeetingPolicy,
    MeetingSnapshot,
    MeetingTurn,
)
from conversation.graph.subgraph import GraphScope


@dataclass
class MeetingScope:
    """一场会议的私有状态，由唯一 owner task 单线程推进。

    只保存轮次、行为、当前话轮和 GraphScope；活动索引与角色预约由 MeetingSessions
    另行维护。取消或失败时必须先 end_act，避免旧话轮误关联后续提交。
    """

    meeting_id: str
    topic: str
    members: tuple[str, ...]
    limits: MeetingLimits
    policy: MeetingPolicy
    token: str
    deadline: float
    priority: int = 0
    status: str = "open"
    reason: str = ""
    cancel_reason: str = ""
    round_no: int = 1
    acts: list[MeetingAct] = field(default_factory=list)
    attempted: list[str] = field(default_factory=list)
    requested: list[str] = field(default_factory=list)
    graph: GraphScope = field(init=False)
    current_speaker: str | None = None
    current_turn_id: str | None = None
    current_act_id: str = ""
    current_audience: tuple[str, ...] = ()
    current_visible_to: tuple[str, ...] = ()
    current_actions: tuple[dict[str, Any], ...] = ()
    owner_task: asyncio.Task | None = None

    def __post_init__(self) -> None:
        """默认建立排除自身的完全有向图。"""
        self.graph = GraphScope(self.members)

    def snapshot(self) -> MeetingSnapshot:
        """返回当前状态的快照，嵌套 Act 与动作全部深拷贝。

        快照只暴露会话私有成员、边和话轮投影，不返回 GraphScope 或 owner task；
        调用方修改嵌套动作不能改写会议终态。
        """
        return MeetingSnapshot(
            meeting_id=self.meeting_id,
            topic=self.topic,
            members=self.members,
            acts=tuple(copy.deepcopy(self.acts)),
            round_no=self.round_no,
            attempted=tuple(self.attempted),
            requested=tuple(self.requested),
            status=self.status,
            reason=self.reason,
            limits=self.limits,
            current_speaker=self.current_speaker,
            current_act_id=self.current_act_id,
            remaining_seconds=(
                max(0.0, self.deadline - time.monotonic())
                if self.status == "open"
                else None
            ),
            current_audience=self.current_audience,
            current_visible_to=self.current_visible_to,
            edges=self.graph.edges(),
        )

    def request_candidate(self, role_id: str) -> None:
        """记录一个不重复的会话回应候选。"""
        if role_id in self.members and role_id not in self.requested:
            self.requested.append(role_id)

    def consume_candidate(self, role_id: str) -> None:
        """角色获得话轮后移除对应候选。"""
        if role_id in self.requested:
            self.requested.remove(role_id)

    def mark_attempted(self, role_id: str) -> None:
        """标记角色在本轮已经获得过话轮。"""
        if role_id not in self.attempted:
            self.attempted.append(role_id)

    def round_complete(self) -> bool:
        """判断本轮是否所有成员都已尝试。"""
        return len(self.attempted) >= len(self.members)

    def advance_round(self) -> None:
        """进入下一轮并清空本轮尝试记录。"""
        self.round_no += 1
        self.attempted.clear()

    def begin_act(self, turn: MeetingTurn, act_id: str) -> None:
        """记录当前话轮，供 ResponseParsed 与 HistoryCommitted 关联。

        begin_act 必须与 end_act 成对；动作列表在开始时清空，取消路径也要清理，
        防止上一轮动作泄漏到下一轮。
        """
        self.current_speaker = turn.speaker_id
        self.current_act_id = act_id
        self.current_audience = turn.audience
        self.current_visible_to = turn.visible_to
        self.current_actions = ()

    def end_act(self) -> None:
        """清除当前话轮上下文。"""
        self.current_speaker = None
        self.current_turn_id = None
        self.current_act_id = ""
        self.current_audience = ()
        self.current_visible_to = ()
        self.current_actions = ()

    def append_act(self, act: MeetingAct) -> bool:
        """按 act_id 去重追加已提交行为。"""
        if any(existing.act_id == act.act_id for existing in self.acts):
            return False
        self.acts.append(act)
        return True

    def has_edge(self, source_id: str, target_id: str) -> bool:
        """查询会话私有边。"""
        return self.graph.allows(source_id, target_id)

    def cut_edge(self, source_id: str, target_id: str) -> None:
        """剪断一条会话私有边。"""
        self.graph.cut(source_id, target_id)

    def restore_edge(self, source_id: str, target_id: str) -> None:
        """恢复一条会话私有边。"""
        self.graph.restore(source_id, target_id)

    def finish(self, status: str, reason: str) -> None:
        """写入终态与原因。"""
        self.status = status
        self.reason = reason
