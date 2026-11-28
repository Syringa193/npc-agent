"""角色域门面：角色目录、生命周期、执行与统一读写。

store 只保存纯历史；打开时恢复历史并装配服务，关闭时先归档再移除。
全局角色 hooks 由管理器持有，新打开的角色通过服务工厂挂到该 parent。
runtime 通过本管理器访问角色；插件通过只读投影或窄接口访问，不直接持有活 Role。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from conversation.role.hooks import RoleHooks

from .role import Role

if TYPE_CHECKING:
    from conversation.role.protocols import (
        AgentTurnHost,
        RoleHooksStack,
        RoleStore,
    )
    from conversation.role.services import RoleServices
    from conversation.role.types import (
        AgentTurnOutcome,
        HistoryEntry,
        RoleCard,
        RolePatch,
        RoleRecord,
        RoleView,
        TurnToken,
    )


class RoleManager:
    """角色域门面：管理角色目录、生命周期、执行与统一读写。"""

    def __init__(
        self,
        store: RoleStore,
        *,
        services_factory: Callable[[str], RoleServices] | None = None,
        hooks_factory: Callable[[RoleHooksStack | None], RoleHooksStack] | None = None,
    ) -> None:
        """绑定存档、可选服务工厂与角色钩子工厂。"""
        self._store = store
        self._services_factory = services_factory
        self._hooks_factory = hooks_factory or (lambda parent: RoleHooks(parent=parent))
        self._roles: dict[str, Role] = {}
        self.global_hooks = self._hooks_factory(None)

    def has(self, role_id: str) -> bool:
        """判断角色是否已打开。"""
        return role_id in self._roles

    def ids(self) -> tuple[str, ...]:
        """返回所有已打开角色的 id。"""
        return tuple(self._roles)

    def new_hooks(self) -> RoleHooksStack:
        """创建绑定全局 parent 的角色钩子栈。"""
        return self._hooks_factory(self.global_hooks)

    def set_services_factory(
        self, factory: Callable[[str], RoleServices] | None
    ) -> None:
        """替换服务工厂；只影响之后新打开的角色。"""
        self._services_factory = factory

    def _require(self, role_id: str) -> Role:
        """取得已打开角色；不存在时抛出 KeyError。"""
        role = self._roles.get(role_id)
        if role is None:
            raise KeyError(role_id)
        return role

    async def run_turn(
        self,
        role_id: str,
        intent_kind: str,
        trigger: dict,
        token: TurnToken,
        role_runtime: AgentTurnHost,
    ) -> AgentTurnOutcome:
        """通过目标角色执行一个回合。"""
        return await self._require(role_id).run_turn(
            intent_kind, trigger, token, role_runtime
        )

    def record_observation(self, role_id: str, entry: HistoryEntry) -> None:
        """通过目标角色记录并持久化一条观察。"""
        role = self._roles.get(role_id)
        if role is not None:
            role.record_observation(entry)

    def update_card(self, role_id: str, updates: dict) -> tuple[str, ...] | None:
        """通过目标角色应用白名单卡更新；不存在时返回 None。"""
        role = self._roles.get(role_id)
        return role.update_card(updates) if role is not None else None

    def apply(self, role_id: str, patch: RolePatch) -> RolePatch:
        """通过目标角色原子应用补丁，并返回实际历史序号。"""
        return self._require(role_id).apply(patch)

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

    def last_seq(self, role_id: str) -> int:
        """返回角色当前知识序号；不存在时返回 0。"""
        role = self._roles.get(role_id)
        return role.last_seq if role is not None else 0

    def open(self, card: RoleCard) -> RoleView:
        """按声明式角色卡打开角色，恢复历史并返回只读视图。"""
        role_id = card.id
        if role_id not in self._roles:
            data = self._store.load(role_id)
            role = Role(card, data.history)
            if self._services_factory is not None:
                role.attach_services(self._services_factory(role_id))
            self._roles[role_id] = role
        return self._roles[role_id].view()

    def close(self, role_id: str) -> bool:
        """移除角色并归档最后状态；保存失败时保留内存角色。"""
        role = self._roles.get(role_id)
        if role is None:
            return False
        self._store.save(role_id, role.history_snapshot())
        self._roles.pop(role_id, None)
        return True

    def load_saved_role(self, role_id: str) -> RoleRecord:
        """读取角色存档记录；不要求角色已经打开。"""
        return self._store.load(role_id)
