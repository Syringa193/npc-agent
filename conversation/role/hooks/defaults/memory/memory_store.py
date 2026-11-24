"""默认记忆的容器与持久化；业务语义留在本插件，写盘复用 role.store。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from conversation.role.store.json_file import (
    atomic_write_json,
    read_json,
)

from .memory_records import MemoryRecord

MEMORY_STORE_VERSION = 1


class MemoryStore:
    """内存存储；支持 to_dict/from_dict 与 JSON save/load。"""

    def __init__(self) -> None:
        """创建空记忆存储与同步游标。"""
        self._records: dict[str, list[MemoryRecord]] = {}
        self._history_seen: dict[str, int] = {}
        self._events_seen: dict[str, set[str]] = {}

    def add(self, record: MemoryRecord) -> None:
        """追加一条记录；同角色同 id 自动去重。"""
        records = self._records.setdefault(record.role_id, [])
        if any(existing.id == record.id for existing in records):
            return
        records.append(record)

    def for_role(self, role_id: str) -> list[MemoryRecord]:
        """返回某角色的记录副本。"""
        return list(self._records.get(role_id, ()))

    def history_seen(self, role_id: str) -> int:
        """返回已同步到的历史条数。"""
        return self._history_seen.get(role_id, 0)

    def set_history_seen(self, role_id: str, value: int) -> None:
        """记录已同步到的历史条数。"""
        self._history_seen[role_id] = value

    def event_seen(self, role_id: str, event_id: str) -> bool:
        """判断事件是否已经同步过。"""
        return event_id in self._events_seen.get(role_id, set())

    def mark_event(self, role_id: str, event_id: str) -> None:
        """标记事件已同步。"""
        self._events_seen.setdefault(role_id, set()).add(event_id)

    def to_dict(self) -> dict[str, Any]:
        """序列化为带版本号的存档字典。"""
        return {
            "version": MEMORY_STORE_VERSION,
            "records": {
                role_id: [record.to_dict() for record in records]
                for role_id, records in self._records.items()
            },
            "history_seen": dict(self._history_seen),
            "events_seen": {
                role_id: sorted(ids) for role_id, ids in self._events_seen.items()
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MemoryStore":
        """从存档字典恢复记忆、同步游标与已见事件。"""
        store = cls()
        for role_id, records in (data.get("records") or {}).items():
            for record in records:
                store.add(MemoryRecord.from_dict(record))
        store._history_seen = {
            str(role_id): int(value)
            for role_id, value in (data.get("history_seen") or {}).items()
        }
        store._events_seen = {
            str(role_id): set(ids)
            for role_id, ids in (data.get("events_seen") or {}).items()
        }
        return store

    def save(self, path: str | Path) -> None:
        """原子写入 JSON 存档。"""
        atomic_write_json(path, self.to_dict())

    @classmethod
    def load(cls, path: str | Path) -> "MemoryStore":
        """读取 JSON 存档；版本过新时拒绝。"""
        data = read_json(path, {})
        if not isinstance(data, dict):
            raise ValueError(f"记忆存档格式错误: {path}")
        version = int(data.get("version", 0))
        if version > MEMORY_STORE_VERSION:
            raise ValueError(
                f"记忆存档版本 {version} 高于当前支持版本 {MEMORY_STORE_VERSION}"
            )
        return cls.from_dict(data)


__all__ = ["MEMORY_STORE_VERSION", "MemoryStore"]
