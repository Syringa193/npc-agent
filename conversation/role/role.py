"""角色门面：声明式角色卡、派生策略、历史与原子写入。

Role 只拥有“我是谁、我知道什么、我说过什么”和写入不变量；上下文、模型、
记忆、压缩、解析、路由、工具与注册表都由 RoleServices 组合。感知到达即记录并
持久化，是否开工由 RoleRuntime 决定；台词在持久化提交点写入历史。每条历史带
单调 seq，供 Turn 记录 knowledge_upto。
"""

from __future__ import annotations

import copy
import time
from dataclasses import asdict, replace
from typing import TYPE_CHECKING

from conversation.role.protocols import AgentTurnHost
from conversation.role.types import (
    AgentTurnOutcome,
    ContextPolicy,
    HistoryEntry,
    RoleCard,
    RolePatch,
    RoleUpdate,
    RoleView,
    ToolPolicy,
    TurnToken,
)

if TYPE_CHECKING:
    from conversation.role.services import RoleServices


class Role:
    """角色状态与不变量的唯一所有者。

    Role 持有声明式卡、私有历史和知识 seq，并从卡实时派生策略；上下文、模型、
    工具与存档等能力由 RoleServices 组合。写入口只有 apply 与 record_observation。
    """

    def __init__(
        self,
        card: RoleCard,
        history: list[HistoryEntry] | None = None,
        state: dict | None = None,
    ) -> None:
        """用角色卡、投影历史与私有状态组装角色；运行期服务随后注入。"""
        self._card = card
        self._history: list[HistoryEntry] = list(history or [])
        self._state = copy.deepcopy(state or {})
        self._seq = max((entry.seq for entry in self._history), default=0)
        self._services: RoleServices | None = None
        self._applying = False
        # 打开角色时就校验配置形状，避免错误延迟到首回合
        ContextPolicy.from_dict(card.context_config)
        ToolPolicy.from_dict(card.tool_config)

    @property
    def id(self) -> str:
        """角色唯一标识。"""
        return self._card.id

    @property
    def card(self) -> RoleCard:
        """当前角色卡的独立副本；调用方不能借嵌套字典修改活状态。"""
        return copy.deepcopy(self._card)

    @property
    def state(self) -> dict:
        """角色私有可变状态的独立副本。"""
        return copy.deepcopy(self._state)

    @property
    def context_policy(self) -> ContextPolicy:
        """从当前角色卡实时派生的上下文策略；不保存独立状态。"""
        return ContextPolicy.from_dict(self._card.context_config)

    @property
    def tool_policy(self) -> ToolPolicy:
        """从当前角色卡实时派生的工具策略；不保存独立状态。"""
        return ToolPolicy.from_dict(self._card.tool_config)

    @property
    def turn_count(self) -> int:
        """已提交的 dialogue 条目数（观察条目不计入）。"""
        return sum(1 for entry in self._history if entry.kind == "dialogue")

    @property
    def last_seq(self) -> int:
        """当前知识序号；Turn 用它记录本回合实际看到了哪一步。"""
        return self._seq

    def attach_services(self, services: RoleServices) -> None:
        """注入角色运行期服务。"""
        self._services = services

    def response_schema(self) -> dict:
        """返回当前角色模型输出协议 schema；具体拼装由 Services 适配。"""
        return self._require_services().response_schema(self)

    def _require_services(self) -> RoleServices:
        """返回已装配的服务；未装配时抛出运行时错误。"""
        if self._services is None:
            raise RuntimeError(f"角色 {self.id} 未配置 RoleServices")
        return self._services

    async def run_turn(
        self,
        trigger: dict,
        token: TurnToken,
        role_runtime: AgentTurnHost,
        message_role: str = "system",
    ) -> AgentTurnOutcome:
        """准备并执行一个角色回合，返回尚未提交的 AgentTurnOutcome。

        这里只协调上下文、模型与工具循环，不写历史、不发 effect、不交付输出；
        提交与交付由外层 Turn 控制。
        """
        return await self._require_services().execute_turn(
            self, trigger, token, role_runtime, message_role
        )

    # -- 历史写入与序号 --------------------------------------------------
    def _next_seq(self) -> int:
        """分配下一个角色内知识序号。"""
        self._seq += 1
        return self._seq

    def record_observation(self, entry: HistoryEntry) -> None:
        """把一条中立观察作为记录追加，不开回合也会立即落盘。"""
        self.apply(RolePatch(history=(entry,)))

    def apply(self, patch: RolePatch, *, persist: bool = True) -> RolePatch:
        """原子应用角色补丁并追加权威记录，返回实际历史序号。

        persist=False 仅用于打开角色时重放记录。更新或记录追加失败都会回滚卡、
        状态、历史与 seq，Store 不会留下未提交的角色变更。
        """
        if self._applying:
            raise RuntimeError(f"角色 {self.id} 正在提交补丁，不能重入 apply")
        if not patch.updates and not patch.history:
            return patch
        if persist and self._services is None:
            raise RuntimeError(f"角色 {self.id} 未配置 RoleServices")

        items: list[tuple[str, object]] = []
        history_positions: list[int] = []
        history_times: list[float] = []
        for update in patch.updates:
            if update.kind == "update_card":
                items.append(
                    (
                        "rolecard_update",
                        {"role_id": self.id, "updates": copy.deepcopy(update.data)},
                    )
                )
            elif update.kind == "replace_state":
                items.append(
                    (
                        "role_state_update",
                        {
                            "role_id": self.id,
                            "state": copy.deepcopy(update.data["state"]),
                        },
                    )
                )
            else:
                items.append(
                    (
                        "role_update",
                        {
                            "role_id": self.id,
                            "kind": update.kind,
                            "data": copy.deepcopy(update.data),
                        },
                    )
                )
        for entry in patch.history:
            recorded_at = time.time()
            history_positions.append(len(items))
            history_times.append(recorded_at)
            items.append(
                (
                    "msg_append",
                    {
                        "role_id": self.id,
                        "entry": _history_data(
                            replace(entry, recorded_at=recorded_at)
                        ),
                    },
                )
            )

        prev_card = copy.deepcopy(self._card) if patch.updates else None
        prev_state = copy.deepcopy(self._state) if patch.updates else None
        prev_seq = self._seq
        prev_len = len(self._history)
        stored: list[HistoryEntry] = []
        self._applying = True
        try:
            if patch.updates:
                self._services.apply_updates(self, patch.updates)
            for entry, position, recorded_at in zip(
                patch.history, history_positions, history_times
            ):
                item = replace(copy.deepcopy(entry), seq=self._next_seq())
                self._history.append(item)
                stored.append(item)
            if patch.updates:
                items.append(
                    (
                        "role_snapshot",
                        {"role_id": self.id, **self.snapshot_data()},
                    )
                )
            if persist and items:
                records = self._services.append_records(items)
                for offset, position in enumerate(history_positions):
                    committed = replace(
                        stored[offset],
                        record_id=str(records[position].seq),
                        recorded_at=history_times[offset],
                    )
                    stored[offset] = committed
                    self._history[prev_len + offset] = committed
        except Exception:
            del self._history[prev_len:]
            if prev_card is not None:
                self._card = prev_card
            if prev_state is not None:
                self._state = prev_state
            self._seq = prev_seq
            raise
        finally:
            self._applying = False
        return RolePatch(
            history=tuple(copy.deepcopy(stored)),
            updates=tuple(copy.deepcopy(patch.updates)),
        )

    def update_card(self, updates: dict) -> tuple[str, ...]:
        """按白名单更新角色卡，id 不可变，开放配置字典采用合并语义。

        先构造新卡并校验 context/tool 配置，再整体替换，避免非法配置污染活角色；
        返回实际生效字段，未知字段静默忽略。
        """
        mutable = {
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
        config_keys = {"data", "context_config", "tool_config", "plugin_config"}
        applied: dict = {}
        for key, value in updates.items():
            if key not in mutable:
                continue
            if key in config_keys:
                if not isinstance(value, dict):
                    raise ValueError(f"角色卡字段 {key} 必须是字典")
                applied[key] = {**getattr(self._card, key), **value}
            else:
                applied[key] = value
        if not applied:
            return ()
        new_card = replace(self._card, **applied)
        # 先校验配置形状，避免卡已替换后派生策略才失败
        if "context_config" in applied:
            ContextPolicy.from_dict(new_card.context_config)
        if "tool_config" in applied:
            ToolPolicy.from_dict(new_card.tool_config)
        self._card = new_card
        return tuple(sorted(applied))

    def replace_state(self, state: dict) -> None:
        """替换角色私有状态；仅接受独立字典副本。"""
        if not isinstance(state, dict):
            raise TypeError("角色状态必须是字典")
        self._state = copy.deepcopy(state)

    def snapshot_data(self) -> dict:
        """返回可重建角色卡与私有状态的完整快照。"""
        return {"card": asdict(self._card), "state": self.state}

    def restore_snapshot(self, card: RoleCard, state: dict) -> None:
        """从权威快照恢复卡与状态，不执行更新 handler。"""
        if card.id != self.id:
            raise ValueError("角色快照 id 与当前角色不匹配")
        if not isinstance(state, dict):
            raise TypeError("角色快照状态必须是字典")
        ContextPolicy.from_dict(card.context_config)
        ToolPolicy.from_dict(card.tool_config)
        self._card = copy.deepcopy(card)
        self._state = copy.deepcopy(state)

    def delete_history(self, *, record_id: str = "", seq: int = 0) -> bool:
        """按记录身份或角色序号从投影中移除历史条目。"""
        before = len(self._history)
        self._history = [
            entry
            for entry in self._history
            if not (
                (record_id and entry.record_id == record_id)
                or (seq and entry.seq == seq)
            )
        ]
        return len(self._history) != before

    def history_snapshot(self, limit: int | None = None) -> tuple[HistoryEntry, ...]:
        """返回与活角色独立的历史快照，并支持 limit。"""
        if limit is None:
            entries = tuple(self._history)
        elif limit <= 0:
            return ()
        else:
            entries = tuple(self._history[-limit:])
        return copy.deepcopy(entries)

    def view(self) -> RoleView:
        """返回跨层只读快照；节点状态与队列不混进角色视图。"""
        return RoleView(
            card=self.card,
            state=self.state,
            turn_count=self.turn_count,
        )


def _history_data(entry: HistoryEntry) -> dict:
    """把投影条目转换成可记录的开放数据。"""
    return {
        "kind": entry.kind,
        "payload": copy.deepcopy(entry.payload),
        "source_id": entry.source_id,
        "message_role": entry.message_role,
        "turn_id": entry.turn_id,
        "recorded_at": entry.recorded_at,
        "meta": copy.deepcopy(entry.meta),
    }
