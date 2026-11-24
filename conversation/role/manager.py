"""角色管理：打开、获取、关闭归档。

store 只存纯数据（历史）；打开时恢复历史，关闭时归档最后状态。
"""

from collections.abc import Callable

from conversation.role.hooks import RoleHooks
from conversation.role.profile import RoleProfile
from conversation.role.services import RoleServices
from conversation.role.store.contracts import RoleStore
from conversation.role.types import RoleCard, RoleView
from conversation.types import HistoryEntry

from .role import Role


class RoleManager:
    """管理角色生命周期：打开、查询、关闭与存档恢复。"""

    def __init__(
        self,
        store: RoleStore,
        *,
        services_factory: Callable[[Role], RoleServices] | None = None,
    ) -> None:
        """绑定存档与可选的服务工厂。"""
        self._store = store
        self._services_factory = services_factory
        self._roles: dict[str, Role] = {}
        # 最里层插件（角色钩子）的全局 parent 归 role 域持有；每个 Role 的
        # RoleHooks 以它为 parent，角色级增量挂在各自子钩子上。
        self.global_hooks = RoleHooks()

    @property
    def store(self) -> RoleStore:
        """当前存档实现。"""
        return self._store

    def set_services_factory(
        self, factory: Callable[[Role], RoleServices] | None
    ) -> None:
        """替换服务工厂；只影响之后新打开的角色。"""
        self._services_factory = factory

    def open(self, profile: RoleProfile | RoleCard) -> Role:
        """打开角色。传 RoleCard 时按卡上的配置装配档案。"""
        if isinstance(profile, RoleCard):
            profile = RoleProfile.from_card(profile)
        role_id = profile.card.id
        if role_id not in self._roles:
            data = self._store.load(role_id)
            role = Role(profile, data.history)
            if self._services_factory is not None:
                role.attach_services(self._services_factory(role))
            self._roles[role_id] = role
        return self._roles[role_id]

    def close(self, role_id: str) -> bool:
        """移除角色并归档最后状态；不存在时返回 False。

        先写档再移除：写档失败时角色仍留在内存中，避免丢最后状态。
        """
        role = self._roles.get(role_id)
        if role is None:
            return False
        self._store.save(role_id, role.history)
        self._roles.pop(role_id, None)
        return True

    def get(self, role_id: str) -> Role | None:
        """按 id 取已打开角色；不存在时返回 None。"""
        return self._roles.get(role_id)

    def all(self) -> list[Role]:
        """返回所有已打开角色。"""
        return list(self._roles.values())

    def ids(self) -> tuple[str, ...]:
        """返回所有已打开角色的 id。"""
        return tuple(self._roles)

    def view(self, role_id: str) -> RoleView | None:
        """返回一个角色的只读视图；不存在时返回 None。"""
        role = self._roles.get(role_id)
        return role.view() if role is not None else None

    def views(self) -> list[RoleView]:
        """返回所有已打开角色的只读视图。"""
        return [role.view() for role in self._roles.values()]

    def history(
        self, role_id: str, limit: int | None = None
    ) -> tuple[HistoryEntry, ...] | None:
        """返回一个角色的中立历史快照；不存在时返回 None。"""
        role = self._roles.get(role_id)
        return role.history_snapshot(limit) if role is not None else None
