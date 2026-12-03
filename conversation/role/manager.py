"""角色域门面：目录、生命周期、记录读取与统一写入口。

RoleStore 拥有角色记录的加载、重放与提交；Manager 只维护活动角色目录、调用
Role 的字段事务并返回只读视图。card 与 history 固定，configs 是开放配置袋；
关闭角色只释放活动对象，不额外落盘。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from .hooks import RoleHooks
from .role import Role
from .types import (
    HistoryEntry,
    RoleCard,
    RolePatch,
    RoleViewOptions,
    RoleState,
    RoleUpdateError,
)

if TYPE_CHECKING:
    from conversation.role.protocols import (
        AgentTurnHost,
        RoleHooksPort,
        RoleStoreProtocol,
        SayDeltaPort,
    )
    from conversation.role.types import (
        AgentTurnOutcome,
        Record,
        RoleView,
        TurnToken,
    )

RoleFactory = Callable[[RoleState, "RoleHooksPort"], Role]


class RoleManager:
    """角色域唯一门面：目录、生命周期、读取与写入口。"""

    def __init__(
        self,
        role_store: "RoleStoreProtocol",
        *,
        role_factory: RoleFactory,
        hooks: "RoleHooksPort | None" = None,
    ) -> None:
        """绑定角色仓储、角色构造器与可替换的共享角色钩子。"""
        self._role_store = role_store
        self._role_factory = role_factory
        self._roles: dict[str, Role] = {}
        self.hooks = hooks if hooks is not None else RoleHooks()

    def has(self, role_id: str) -> bool:
        """判断角色是否已打开。"""
        return role_id in self._roles

    def ids(self) -> tuple[str, ...]:
        """返回所有已打开角色的 id。"""
        return tuple(self._roles)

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
        *,
        history_exclude_seq: int = 0,
        say_stream: SayDeltaPort | None = None,
    ) -> AgentTurnOutcome:
        """通过目标角色执行一个回合；排除当前触发观察并转发台词投影端口。"""
        return await self._require(role_id).run_turn(
            trigger,
            token,
            role_runtime,
            message_role,
            history_exclude_seq=history_exclude_seq,
            say_stream=say_stream,
        )

    def apply(self, role_id: str, patch: RolePatch) -> RolePatch:
        """通过唯一写入口提交字段补丁；角色不存在时明确拒绝。"""
        role = self._roles.get(role_id)
        if role is None:
            raise RoleUpdateError(f"角色不存在: {role_id}")
        return role.apply_patch(patch)

    def view(
        self, role_id: str, options: RoleViewOptions | None = None
    ) -> "RoleView | None":
        """返回角色只读快照；读取范围统一由 RoleViewOptions 描述。"""
        role = self._roles.get(role_id)
        if role is None:
            return None
        base = role.view()
        if options is None:
            return base
        history = base.history
        if options.include_history:
            history = tuple(
                entry
                for entry in role.history_snapshot(options.history_limit)
                if entry.seq > options.history_after_seq
            )
        records: tuple[Record, ...] = ()
        if options.include_records:
            records = tuple(
                record
                for record in self._role_store.records(role_id)
                if (
                    record.seq > options.record_after_seq
                    and (
                        options.record_kinds is None
                        or record.kind in options.record_kinds
                    )
                )
            )
            if options.record_limit is not None:
                records = records[: options.record_limit]
        return replace(base, history=history, records=records)

    def records(self, role_id: str) -> list["Record"]:
        """返回角色全部权威记录，包含已关闭角色；供审计与存档读取。"""
        return self._role_store.records(role_id)

    def open(
        self,
        card: RoleCard,
        *,
        configs: dict[str, Any] | None = None,
    ) -> "RoleView":
        """从 RoleStore 加载角色状态并登记活动角色。"""
        role_id = card.id
        existing = self._roles.get(role_id)
        if existing is not None:
            return existing.view()
        state = self._role_store.load(role_id, card, configs or {})
        role = self._role_factory(state, self.hooks)
        self._roles[role_id] = role
        return role.view()

    def close(self, role_id: str) -> bool:
        """移除角色；所有变更已在写入时提交，关闭不额外落盘。"""
        return self._roles.pop(role_id, None) is not None

    def rebuild_history(self, role_id: str) -> tuple[HistoryEntry, ...]:
        """从 RoleStore 重放历史并恢复当前角色的内存投影。"""
        role = self._require(role_id)
        state = self._role_store.load(
            role_id,
            role.card,
            role.configs,
            ensure_open=False,
        )
        return role.restore_history(state.history, last_seq=state.last_seq)
