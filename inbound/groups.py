"""输入侧组/区域索引：把组名展开成角色 id。

GroupRouter 只维护静态成员索引并把组名展开为收件人；broadcast 仅调用工厂生成
结果，不负责投递、激活或角色状态。单角色或无组织概念的游戏可以不用，它是
输入层工具而非插件组件。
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
