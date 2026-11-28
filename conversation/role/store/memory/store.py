"""角色记忆容器：去重、同步游标与 JSON 持久化。

记录按 role_id 隔离，同 id 去重；历史与事件游标支持增量同步。查询返回深拷贝，
写盘复用 role.store 的原子 JSON 工具，业务语义不进入文件基础设施。
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from conversation.role.store.json_file import atomic_write_json, read_json

from .records import MemoryRecord

MEMORY_STORE_VERSION = 1


class MemoryStore:
    """内存存储；支持独立记录读取与 JSON save/load。"""

    def __init__(self) -> None:
        """创建空记忆存储与同步游标。"""
        self._records: dict[str, list[MemoryRecord]] = {}
        self._history_seen: dict[str, int] = {}
        self._events_seen: dict[str, set[str]] = {}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MemoryStore":
        """从当前版本存档字典恢复记忆、同步游标与已见事件。"""
        if data.get("version") != MEMORY_STORE_VERSION:
            raise ValueError(
                f"不支持记忆存档版本 {data.get('version')}，"
                f"当前版本为 {MEMORY_STORE_VERSION}"
            )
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

    def add(self, record: MemoryRecord) -> None:
        """追加一条记录；同角色同 id 自动去重。"""
        records = self._records.setdefault(record.role_id, [])
        if any(existing.id == record.id for existing in records):
            return
        records.append(copy.deepcopy(record))

    def set_history_seen(self, role_id: str, value: int) -> None:
        """记录已同步到的角色知识 seq。"""
        self._history_seen[role_id] = value

    def mark_event(self, role_id: str, event_id: str) -> None:
        """标记事件已同步。"""
        self._events_seen.setdefault(role_id, set()).add(event_id)

    def history_seen(self, role_id: str) -> int:
        """返回已同步到的角色知识 seq。"""
        return self._history_seen.get(role_id, 0)

    def event_seen(self, role_id: str, event_id: str) -> bool:
        """判断事件是否已经同步过。"""
        return event_id in self._events_seen.get(role_id, set())

    def for_role(self, role_id: str) -> list[MemoryRecord]:
        """返回某角色记录的独立深拷贝。"""
        return copy.deepcopy(self._records.get(role_id, ()))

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

    def save(self, path: str | Path) -> None:
        """原子写入 JSON 存档。"""
        atomic_write_json(path, self.to_dict())

    @classmethod
    def load(cls, path: str | Path) -> "MemoryStore":
        """读取当前版本 JSON 存档；旧版或新版均拒绝。"""
        data = read_json(path, {})
        if not isinstance(data, dict):
            raise ValueError(f"记忆存档格式错误: {path}")
        return cls.from_dict(data)


__all__ = ["MEMORY_STORE_VERSION", "MemoryStore"]
