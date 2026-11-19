"""角色管理：打开（自动从存档恢复历史）、获取、保存。

store 只存纯数据（历史 + 启动模式）；序列化/反序列化在这里（role 域）完成。
"""

from collections.abc import Callable

from npc_agent.conversation.role.card import RoleCard
from npc_agent.conversation.role.hooks import RoleHooks
from npc_agent.conversation.role.profile import RoleProfile
from npc_agent.conversation.role.services import RoleServices
from npc_agent.conversation.role.store.contracts import RoleStore
from npc_agent.shared.start_mode import parse_start_mode

from .role import Role


class RoleManager:
    def __init__(
        self,
        store: RoleStore,
        *,
        services_factory: Callable[[Role], RoleServices] | None = None,
    ) -> None:
        self._store = store
        self._services_factory = services_factory
        self._roles: dict[str, Role] = {}
        # 最里层插件（角色钩子）的全局 parent 归 role 域持有；每个 Role 的
        # RoleHooks 以它为 parent，角色级增量挂在各自子钩子上。
        self.global_hooks = RoleHooks()

    @property
    def store(self) -> RoleStore:
        return self._store

    def set_services_factory(
        self, factory: Callable[[Role], RoleServices] | None
    ) -> None:
        self._services_factory = factory

    def open(self, profile: RoleProfile | RoleCard) -> Role:
        """打开角色。传 RoleCard 时使用默认档案。"""
        if isinstance(profile, RoleCard):
            profile = RoleProfile(card=profile)
        role_id = profile.card.id
        if role_id not in self._roles:
            data = self._store.load(role_id)
            role = Role(profile, data.history)
            if data.start_mode:
                role.set_start_mode(parse_start_mode(data.start_mode))
            if self._services_factory is not None:
                role.attach_services(self._services_factory(role))
            self._roles[role_id] = role
        return self._roles[role_id]

    def get(self, role_id: str) -> Role | None:
        return self._roles.get(role_id)

    def all(self) -> list[Role]:
        return list(self._roles.values())

    def close(self, role_id: str) -> bool:
        """移除角色并归档最后状态；不存在时返回 False。"""
        role = self._roles.pop(role_id, None)
        if role is None:
            return False
        self._store.save(role_id, role.history, role.start_mode.value)
        return True

    def save(self, role: Role) -> None:
        self._store.save(role.card.id, role.history, role.start_mode.value)