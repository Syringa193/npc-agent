"""会议会话索引：活动会话、角色预约与成员增删。

只维护 meeting_id→scope 与 role_id→scope 双索引，不解释 Effect、Act 或发言顺序；
单场会议状态机仍归 MeetingScope/MeetingRuntime，预约冲突在这里统一裁决。
"""

from __future__ import annotations

from conversation.extension.meeting.scope import MeetingScope
from conversation.extension.meeting.types import MeetingError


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


__all__ = ["MeetingSessions"]
