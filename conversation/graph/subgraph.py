"""图作用域：在成员集合上叠加私有边，不修改全局拓扑。

会话/会议/场景可以用一个作用域表示“这些人之间默认全连接，但允许外界
临时剪边”。作用域只回答成员与边是否允许，不持有角色状态、消息或调度。
"""

from __future__ import annotations

from collections.abc import Iterable


class GraphScope:
    """成员范围内的私有有向图；默认完全连接，可单独剪断方向。"""

    def __init__(self, members: Iterable[str] = ()) -> None:
        """创建成员集合与空的剪边集合。"""
        self._members: set[str] = set(members)
        self._blocked: set[tuple[str, str]] = set()

    # -- 成员 ------------------------------------------------------------
    def add_member(self, role_id: str) -> None:
        """加入成员；新成员与现有成员自动形成双向边。"""
        self._members.add(role_id)

    def remove_member(self, role_id: str) -> None:
        """移除成员及其全部剪边记录。"""
        self._members.discard(role_id)
        self._blocked = {
            edge for edge in self._blocked if role_id not in edge
        }

    def members(self) -> tuple[str, ...]:
        """返回排序后的成员。"""
        return tuple(sorted(self._members))

    def contains(self, role_id: str) -> bool:
        """判断角色是否在作用域内。"""
        return role_id in self._members

    # -- 边 --------------------------------------------------------------
    def allows(self, source_id: str, target_id: str) -> bool:
        """判断一条有向边是否允许通过。"""
        if source_id == target_id:
            return False
        if source_id not in self._members or target_id not in self._members:
            return False
        return (source_id, target_id) not in self._blocked

    def cut(self, source_id: str, target_id: str) -> None:
        """剪断一条方向。"""
        if source_id in self._members and target_id in self._members:
            self._blocked.add((source_id, target_id))

    def restore(self, source_id: str, target_id: str) -> None:
        """恢复一条方向。"""
        self._blocked.discard((source_id, target_id))

    def edges(self) -> tuple[tuple[str, str], ...]:
        """返回当前全部允许的边（排序后）。"""
        return tuple(
            (source, target)
            for source in sorted(self._members)
            for target in sorted(self._members)
            if self.allows(source, target)
        )

    def snapshot(self) -> dict:
        """返回成员与剪边快照。"""
        return {
            "members": list(self.members()),
            "blocked": [list(edge) for edge in sorted(self._blocked)],
        }


__all__ = ["GraphScope"]
