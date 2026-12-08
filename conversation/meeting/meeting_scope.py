"""会议会话状态：单场私有状态、活动索引与守卫会话的边界规则。

MeetingScope 保存单场会议可变状态（轮次/acts/当前话轮/GraphScope），MeetingSessions
维护 meeting_id/role_id 双索引与角色预约，SessionBoundary 按预约、私有边与当前话轮
收窄 Effect。三者共同构成会话的结构状态与边界；单场状态机仍由 MeetingRuntime 驱动，
预约索引与单场状态职责分离，不互相合并。
"""

from __future__ import annotations

import asyncio
import copy
import time
from dataclasses import dataclass, field, replace
from typing import Any

from conversation.graph.subgraph import GraphScope
from conversation.types import Activation, Effect, EffectDrop

from .meeting_policy import MeetingPolicy
from .meeting_types import (
    MeetingAct,
    MeetingError,
    MeetingLimits,
    MeetingSnapshot,
    MeetingTurn,
)


@dataclass
class MeetingScope:
    """一场会议的私有状态，由唯一 owner task 单线程推进。

    只保存轮次、行为、当前话轮和 GraphScope；活动索引与角色预约由 MeetingSessions
    另行维护。取消或失败时必须先 end_act，避免旧话轮误关联后续提交；finish_task
    是共享的终态屏障，保证并发收尾只执行一次。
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
    closing: bool = False
    round_no: int = 1
    acts: list[MeetingAct] = field(default_factory=list)
    attempted: list[str] = field(default_factory=list)
    requested: list[str] = field(default_factory=list)
    graph: GraphScope = field(init=False)
    current_speaker: str | None = None
    current_act_id: str = ""
    current_audience: tuple[str, ...] = ()
    current_visible_to: tuple[str, ...] = ()
    current_actions: tuple[dict[str, Any], ...] = ()
    current_actions_step: int = -1
    current_has_tools: bool = False
    current_tools_step: int = -1
    owner_task: asyncio.Task | None = None
    finish_task: asyncio.Task | None = None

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
            priority=self.priority,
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
        """进入下一轮并清空本轮尝试与点名候选。"""
        self.round_no += 1
        self.attempted.clear()
        self.requested.clear()

    def begin_act(self, turn: MeetingTurn, act_id: str) -> None:
        """记录当前话轮，供 ResponseParsed 与 RolePatchCommitted 关联。

        begin_act 必须与 end_act 成对；动作列表在开始时清空，取消路径也要清理，
        防止上一轮动作泄漏到下一轮。
        """
        self.current_speaker = turn.speaker_id
        self.current_act_id = act_id
        self.current_audience = turn.audience
        self.current_visible_to = turn.visible_to
        self.current_actions = ()
        self.current_actions_step = -1
        self.current_has_tools = False
        self.current_tools_step = -1

    def end_act(self) -> None:
        """清除当前话轮上下文。"""
        self.current_speaker = None
        self.current_act_id = ""
        self.current_audience = ()
        self.current_visible_to = ()
        self.current_actions = ()
        self.current_actions_step = -1
        self.current_has_tools = False
        self.current_tools_step = -1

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


class MeetingSessions:
    """活动会议与角色预约的唯一索引。"""

    def __init__(self) -> None:
        """创建空会话索引。"""
        self._scopes: dict[str, MeetingScope] = {}
        self._role_sessions: dict[str, MeetingScope] = {}

    def add(self, scope: MeetingScope) -> None:
        """注册会话并预约全部成员。"""
        for role_id in scope.members:
            if role_id in self._role_sessions:
                raise MeetingError("role_reserved")
        self._scopes[scope.meeting_id] = scope
        for role_id in scope.members:
            self._role_sessions[role_id] = scope

    def remove(self, scope: MeetingScope) -> None:
        """删除会话并释放仍属于它的角色预约。"""
        if self._scopes.get(scope.meeting_id) is scope:
            self._scopes.pop(scope.meeting_id, None)
        for role_id in scope.members:
            if self._role_sessions.get(role_id) is scope:
                self._role_sessions.pop(role_id, None)

    def add_member(self, scope: MeetingScope, role_id: str) -> None:
        """预约新成员并让其加入会话子图。"""
        if role_id in scope.members:
            raise MeetingError("already_member")
        if role_id in self._role_sessions:
            raise MeetingError("role_reserved")
        scope.members = (*scope.members, role_id)
        scope.graph.add_member(role_id)
        self._role_sessions[role_id] = scope

    def remove_member(self, scope: MeetingScope, role_id: str) -> None:
        """释放成员预约，并移除其会话边与本轮记录。"""
        if role_id not in scope.members:
            raise MeetingError("not_member")
        scope.members = tuple(
            member_id for member_id in scope.members if member_id != role_id
        )
        scope.graph.remove_member(role_id)
        scope.attempted = [
            member_id for member_id in scope.attempted if member_id != role_id
        ]
        scope.requested = [
            member_id for member_id in scope.requested if member_id != role_id
        ]
        if self._role_sessions.get(role_id) is scope:
            self._role_sessions.pop(role_id, None)

    def get(self, meeting_id: str) -> MeetingScope | None:
        """返回活动会话。"""
        return self._scopes.get(meeting_id)

    def active_ids(self) -> tuple[str, ...]:
        """返回全部活动会话标识。"""
        return tuple(self._scopes)

    def for_role(self, role_id: str) -> MeetingScope | None:
        """返回角色当前所属会话。"""
        return self._role_sessions.get(role_id)

    def for_token(self, token: object) -> MeetingScope | None:
        """按预约令牌查找会话。"""
        for scope in self._scopes.values():
            if scope.token == token:
                return scope
        return None


class SessionBoundary:
    """按会议预约、私有边与当前话轮收窄 Effect。"""

    def __init__(self, sessions: MeetingSessions) -> None:
        """绑定会话索引。"""
        self._sessions = sessions

    def route(self, effect: Effect, *, commit: bool = True) -> Effect | EffectDrop:
        """执行会话边界、私有边与私有任务静音规则。

        同一会话角色不能跨会或越边；当前话轮同时受 audience 与 visible_to 约束。
        请求激活只登记候选并降为 NEVER，实际开工由 floor 决定；外部输入仅允许
        perceive/speech/cancel，且一律静音。commit=False 只做拒绝/盖章，不写入
        候选，供 middleware 与因果校验前的预检使用。
        """
        source_scope = self._sessions.for_role(effect.source_id)
        target_scope = self._sessions.for_role(effect.target_id)
        token = effect.meta.get("_meeting_token")
        if source_scope is not None:
            if target_scope is not None and target_scope is not source_scope:
                return EffectDrop(effect, "cross_session")
            if effect.target_id not in source_scope.members:
                return EffectDrop(effect, "outside_session")
            if not source_scope.has_edge(effect.source_id, effect.target_id):
                return EffectDrop(effect, "session_edge_cut")
            stamped = replace(
                effect,
                meta={
                    **effect.meta,
                    "meeting_id": source_scope.meeting_id,
                    "_meeting_token": source_scope.token,
                },
            )
            if source_scope.current_speaker is not None:
                if effect.target_id not in source_scope.current_audience:
                    return EffectDrop(effect, "outside_audience")
                if effect.target_id not in source_scope.current_visible_to:
                    return EffectDrop(effect, "not_visible")
            if effect.activation in (Activation.AUTO, Activation.FORCE):
                if not commit:
                    return stamped
                source_scope.request_candidate(effect.target_id)
                return replace(stamped, activation=Activation.NEVER)
            return stamped
        if target_scope is not None:
            if token == target_scope.token:
                return effect
            if effect.kind not in {"perceive", "speech", "cancel"}:
                return EffectDrop(effect, "session_private_blocked")
            return replace(effect, activation=Activation.NEVER)
        return effect


__all__ = ["MeetingScope", "MeetingSessions", "SessionBoundary"]
