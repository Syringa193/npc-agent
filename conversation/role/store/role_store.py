"""角色记录仓储：编码/解码、首次打开、状态重放与历史重建。

RoleStore 只处理角色记录的稳定形状：card 与 history 固定，configs 是开放的
可选配置袋。它返回 RoleState 或已提交历史，不持有活 Role，也不执行字段校验；
具体角色状态与原子事务仍由 Role/services 负责。
"""

from __future__ import annotations

import copy
from dataclasses import asdict, replace
from typing import TYPE_CHECKING, Any

from conversation.role.types import (
    HistoryEntry,
    Record,
    RoleCard,
    RoleState,
    RoleUpdate,
)

if TYPE_CHECKING:
    from conversation.role.protocols import StoreProtocol


class RoleStore:
    """角色状态记录的唯一编码与重放入口。"""

    def __init__(self, records: StoreProtocol) -> None:
        """绑定通用记录存储。"""
        self._records = records

    def load(
        self,
        role_id: str,
        card: RoleCard,
        configs: dict[str, Any],
        *,
        ensure_open: bool = True,
    ) -> RoleState:
        """读取角色记录并重放为状态；首次打开时写入初始快照。"""
        records = self._records.read()
        role_records = [
            record for record in records if self._belongs(record, role_id)
        ]
        if ensure_open and not role_records:
            role_records = [
                self._records.append(
                    "role_opened",
                    self._snapshot_data(role_id, card, configs),
                )
            ]
        projection = _Projection(copy.deepcopy(card), copy.deepcopy(configs))
        for record in role_records:
            projection.apply(record)
        return projection.freeze()

    def save(
        self,
        role_id: str,
        *,
        card: RoleCard,
        configs: dict[str, Any],
        updates: tuple[RoleUpdate, ...],
        history: tuple[HistoryEntry, ...],
    ) -> tuple[HistoryEntry, ...]:
        """原子写入字段审计、历史追加与最新快照，返回已提交历史。"""
        audit = [update for update in updates if update.field != "history"]
        items: list[tuple[str, dict]] = [
            ("role_update", self._update_data(role_id, update))
            for update in audit
        ]
        history_start = len(items)
        items.extend(
            ("msg_append", self._append_data(role_id, entry))
            for entry in history
        )
        if any(update.field in {"card", "configs"} for update in audit):
            items.append(
                ("role_snapshot", self._snapshot_data(role_id, card, configs))
            )
        if not items:
            return ()
        records = self._records.append_many(items)
        return tuple(
            replace(copy.deepcopy(entry), seq=records[history_start + index].seq)
            for index, entry in enumerate(history)
        )

    def records(self, role_id: str) -> list[Record]:
        """返回属于指定角色的全部记录。"""
        return [
            record
            for record in self._records.read()
            if self._belongs(record, role_id)
        ]

    @staticmethod
    def _belongs(record: Record, role_id: str) -> bool:
        """判断记录是否属于指定角色。"""
        return isinstance(record.data, dict) and record.data.get("role_id") == role_id

    @staticmethod
    def _snapshot_data(
        role_id: str, card: RoleCard, configs: dict[str, Any]
    ) -> dict:
        """生成 role_opened/role_snapshot 的完整状态数据。"""
        return {
            "role_id": role_id,
            "card": asdict(card),
            "configs": copy.deepcopy(configs),
        }

    @staticmethod
    def _update_data(role_id: str, update: RoleUpdate) -> dict:
        """生成一条字段更新审计记录。"""
        return {
            "role_id": role_id,
            "field": update.field,
            "value": RoleStore._field_data(update.value),
        }

    @staticmethod
    def _append_data(role_id: str, entry: HistoryEntry) -> dict:
        """生成一条历史追加记录。"""
        return {"role_id": role_id, "entry": RoleStore._history_data(entry)}

    @staticmethod
    def _field_data(value: Any) -> Any:
        """把字段值转换成可记录的 JSON 兼容投影。"""
        if isinstance(value, RoleCard):
            return asdict(value)
        if isinstance(value, HistoryEntry):
            return RoleStore._history_data(value)
        return copy.deepcopy(value)

    @staticmethod
    def _history_data(entry: HistoryEntry) -> dict:
        """把历史条目转换成可记录的开放数据。"""
        return {
            "kind": entry.kind,
            "payload": copy.deepcopy(entry.payload),
            "source_id": entry.source_id,
            "message_role": entry.message_role,
            "turn_id": entry.turn_id,
            "recorded_at": entry.recorded_at,
            "meta": copy.deepcopy(entry.meta),
        }


class _Projection:
    """重放过程中的可变角色状态。"""

    def __init__(self, card: RoleCard, configs: dict[str, Any]) -> None:
        """用打开时的兜底状态初始化投影。"""
        self.card = card
        self.configs = configs
        self.history: list[HistoryEntry] = []
        self.last_seq = 0

    def apply(self, record: Record) -> None:
        """把一条角色记录折叠进当前投影。"""
        data = record.data
        if record.kind in {"role_opened", "role_snapshot"}:
            self.card = RoleCard(**copy.deepcopy(data["card"]))
            self.configs = copy.deepcopy(data.get("configs") or {})
            return
        if record.kind == "msg_append":
            self.history.append(self._entry(record))
            self.last_seq = max(self.last_seq, record.seq)
            return
        if record.kind == "msg_modify":
            self._replace(self._entry(record))
            self.last_seq = max(self.last_seq, record.seq)
            return
        if record.kind == "msg_delete":
            target = int(data.get("seq", 0))
            self.history = [entry for entry in self.history if entry.seq != target]
            self.last_seq = max(self.last_seq, record.seq)

    def freeze(self) -> RoleState:
        """返回不可变角色状态快照。"""
        return RoleState(
            card=copy.deepcopy(self.card),
            configs=copy.deepcopy(self.configs),
            history=tuple(copy.deepcopy(self.history)),
            last_seq=self.last_seq,
        )

    @staticmethod
    def _entry(record: Record) -> HistoryEntry:
        """从记录中解码历史条目。"""
        raw = copy.deepcopy(record.data["entry"])
        if record.kind == "msg_append":
            raw["seq"] = record.seq
        else:
            raw["seq"] = int(record.data.get("seq", 0))
        return HistoryEntry(**raw)

    def _replace(self, entry: HistoryEntry) -> None:
        """按序号替换历史条目；不存在时追加。"""
        for index, current in enumerate(self.history):
            if current.seq == entry.seq:
                self.history[index] = entry
                return
        self.history.append(entry)


__all__ = ["RoleStore"]
