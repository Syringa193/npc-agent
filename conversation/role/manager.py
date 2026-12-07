"""角色域门面：目录、生命周期、记录读取与统一写入口。

RoleStore 拥有角色记录的加载、重放与提交；Manager 只维护活动角色目录、调用
Role 的字段事务并返回只读视图。card 与 history 固定，configs 是开放配置袋；
关闭角色只释放活动对象并写一条派生检查点，不改变权威状态。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from .hooks import RoleHooks
from .role import Role
from .types import (
    HistoryEntry,
    HistoryObservation,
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

    def record_observation(
        self,
        role_id: str,
        observation: HistoryObservation | HistoryEntry,
    ) -> HistoryEntry:
        """渲染并追加一条角色视角历史；返回实际提交的条目。"""
        role = self._roles.get(role_id)
        if role is None:
            raise RoleUpdateError(f"角色不存在: {role_id}")
        entry = role.render_history(observation)
        patch = role.apply_patch(RolePatch.history_append(entry))
        for update in patch.updates:
            if update.field != "history":
                continue
            values = (
                update.value
                if isinstance(update.value, (list, tuple))
                else (update.value,)
            )
            if values and isinstance(values[-1], HistoryEntry):
                return values[-1]
        return entry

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
        """移除角色并写派生检查点；权威状态已在写入时提交。"""
        role = self._roles.pop(role_id, None)
        if role is None:
            return False
        self._write_checkpoint(role_id, role)
        return True

    def _write_checkpoint(self, role_id: str, role: Role) -> None:
        """关闭时强制写派生快照；失败不影响关闭。"""
        try:
            self._role_store.checkpoint_if_due(
                role_id,
                card=role.card,
                configs=role.configs,
                history=role.history_snapshot(),
                last_seq=role.last_seq,
                force=True,
            )
        except Exception:
            logging.getLogger(__name__).exception(
                "角色关闭检查点写入失败: %s", role_id
            )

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
