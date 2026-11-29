"""角色域门面：角色目录、生命周期、记录重放与统一读写。

角色状态是记录流的投影；打开时按顺序重放 rolecard_update、role_state_update、
role_update、msg_append 与 msg_delete。所有写入口先追加记录再修改内存，关闭只释放
资源，不再保存独立历史快照。
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import asdict
from typing import TYPE_CHECKING

from conversation.role.hooks import RoleHooks

from .role import Role
from .types import HistoryEntry, RoleCard, RolePatch, RoleUpdate

if TYPE_CHECKING:
    from conversation.role.protocols import AgentTurnHost, RoleHooksStack
    from conversation.role.services import RoleServices
    from conversation.role.types import (
        AgentTurnOutcome,
        Record,
        RecordStore,
        RoleView,
        TurnToken,
    )


class RoleManager:
    """角色域门面：管理角色目录、生命周期、记录重放与统一收发。"""

    def __init__(
        self,
        records: RecordStore,
        *,
        services_factory: Callable[[str], RoleServices] | None = None,
        hooks_factory: Callable[[RoleHooksStack | None], RoleHooksStack] | None = None,
    ) -> None:
        """绑定记录端口、可选服务工厂与角色钩子工厂。"""
        self._records = records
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
        trigger: dict,
        token: TurnToken,
        role_runtime: AgentTurnHost,
        message_role: str = "system",
    ) -> AgentTurnOutcome:
        """通过目标角色执行一个回合。"""
        return await self._require(role_id).run_turn(
            trigger, token, role_runtime, message_role
        )

    def record_observation(self, role_id: str, entry: HistoryEntry) -> None:
        """通过目标角色记录并持久化一条观察。"""
        role = self._roles.get(role_id)
        if role is not None:
            role.record_observation(entry)

    def update_card(self, role_id: str, updates: dict) -> tuple[str, ...] | None:
        """通过统一补丁更新角色卡；不存在时返回 None。"""
        role = self._roles.get(role_id)
        if role is None:
            return None
        before = role.card
        role.apply(RolePatch(updates=(RoleUpdate("update_card", updates),)))
        after = role.card
        return tuple(
            key
            for key in updates
            if key in {
                "name",
                "persona",
                "goals",
                "secrets",
                "fallback_lines",
                "data",
                "context_config",
                "tool_config",
                "plugin_config",
            }
            and getattr(before, key) != getattr(after, key)
        )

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
        """返回一个角色的中立历史投影；不存在时返回 None。"""
        role = self._roles.get(role_id)
        return role.history_snapshot(limit) if role is not None else None

    def records(self, role_id: str) -> list["Record"]:
        """返回属于一个角色的全部权威记录。"""
        return [
            record
            for record in self._records.read()
            if self._belongs(record, role_id)
        ]

    def last_seq(self, role_id: str) -> int:
        """返回角色当前知识序号；不存在时返回 0。"""
        role = self._roles.get(role_id)
        return role.last_seq if role is not None else 0

    def open(self, card: RoleCard) -> RoleView:
        """按记录流重建角色；同一角色重复打开返回当前视图。"""
        role_id = card.id
        if role_id not in self._roles:
            records = self._records.read()
            if not any(self._belongs(record, role_id) for record in records):
                self._records.append(
                    "role_opened",
                    {"role_id": role_id, "card": asdict(card), "state": {}},
                )
                records = self._records.read()
            role = Role(card)
            if self._services_factory is not None:
                role.attach_services(self._services_factory(role_id))
            for record in records:
                if self._belongs(record, role_id):
                    self._replay(role, record)
            self._roles[role_id] = role
        return self._roles[role_id].view()

    def close(self, role_id: str) -> bool:
        """移除角色；所有变更已在写入时提交，关闭不额外落盘。"""
        return self._roles.pop(role_id, None) is not None

    @staticmethod
    def _belongs(record: "Record", role_id: str) -> bool:
        """判断记录是否属于指定角色。"""
        return isinstance(record.data, dict) and record.data.get("role_id") == role_id

    @staticmethod
    def _replay(role: Role, record: "Record") -> None:
        """把权威快照与消息记录折叠进角色投影，不重放更新 handler。"""
        data = record.data
        if record.kind in {"role_opened", "role_snapshot"}:
            role.restore_snapshot(
                RoleCard(**copy.deepcopy(data["card"])),
                copy.deepcopy(data["state"]),
            )
        elif record.kind == "msg_append":
            raw = copy.deepcopy(data["entry"])
            raw["record_id"] = str(record.seq)
            role.apply(
                RolePatch(history=(HistoryEntry(**raw),)),
                persist=False,
            )
        elif record.kind == "msg_delete":
            role.delete_history(
                record_id=str(data.get("record_id", "")),
                seq=int(data.get("seq", 0)),
            )
