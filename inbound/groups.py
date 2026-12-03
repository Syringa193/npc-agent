"""输入侧组/区域索引：把组名展开成角色 id。

GroupRouter 是唯一的组成员索引，支持装配期静态构造与运行期 join/leave；
adapters.group_resolver 是它的静态便捷包装。索引只展开收件人，不投递、不激活，
也不推断运行时世界状态。单角色或无组织概念的游戏可以不用，它是输入层工具。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from inbound.adapters import EngineEvent

T = TypeVar("T")


@dataclass
class Group:
    """一个组/区域的成员集合。"""

    id: str
    members: set[str] = field(default_factory=set)


class GroupRouter:
    """组名到角色 id 的索引与展开工具。"""

    def __init__(self) -> None:
        """创建空组索引。"""
        self._groups: dict[str, Group] = {}

    def add_group(self, group_id: str, members: Iterable[str] = ()) -> Group:
        """创建组或向已有组追加成员。"""
        group = self._groups.get(group_id)
        if group is None:
            group = Group(group_id)
            self._groups[group_id] = group
        group.members.update(members)
        return group

    def join(self, group_id: str, role_id: str) -> None:
        """把角色加入组。"""
        self.add_group(group_id).members.add(role_id)

    def leave(self, group_id: str, role_id: str) -> None:
        """把角色移出组（组不存在时无操作）。"""
        group = self._groups.get(group_id)
        if group is not None:
            group.members.discard(role_id)

    def members(self, group_id: str) -> list[str]:
        """返回组内排序后的成员；未知组返回空列表。"""
        group = self._groups.get(group_id)
        return sorted(group.members) if group is not None else []

    def expand(self, target: str) -> list[str]:
        """组名 -> 成员列表；不是组就当作单个角色 id。"""
        group = self._groups.get(target)
        if group is not None:
            return sorted(group.members)
        return [target]

    def broadcast(self, target: str, factory: Callable[[str], T]) -> list[T]:
        """把组展开后对每个成员调用工厂，返回结果列表。"""
        return [factory(role_id) for role_id in self.expand(target)]

    def resolver(
        self, default: Iterable[str] | None = None
    ) -> Callable[[EngineEvent], list[str]]:
        """导出按本索引解析受众的 AudienceResolver。

        audience 为空时使用 default（排序去重），未知 audience 视为单个角色 id；
        解析始终反映当前成员，运行期 join/leave 立即生效。
        """
        fallback = sorted(set(default)) if default is not None else []

        def resolve(event: EngineEvent) -> list[str]:
            """把 audience 解释为稳定的收件人列表。"""
            audience = event.audience
            if audience is None:
                return list(fallback)
            return self.expand(audience)

        return resolve