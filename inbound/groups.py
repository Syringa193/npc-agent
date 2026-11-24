"""输入侧组/区域索引：把组名展开成角色 id。

外部信息可能按组到达（某个大区域发生了什么），用 GroupRouter 提前把它分发
给该区域内的角色。它只做成员索引与投递展开，不拥有角色状态，也不做激活判断；
单角色或无组织概念的游戏可以不用。它是输入层工具，不是插件组件。
"""

from dataclasses import dataclass, field
from typing import Callable, Iterable, TypeVar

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
