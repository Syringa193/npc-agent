"""角色记忆容器：去重、同步游标与 JSON 持久化。

记录按 role_id 隔离，同 id 去重；历史水位支持增量同步。查询返回深拷贝，
写盘复用 role.store 的原子 JSON 工具，业务语义不进入文件基础设施。
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from conversation.role.store.json_file import atomic_write_json, read_json

from .records import MemoryRecord


class MemoryStore:
    """内存存储；支持独立记录读取与 JSON save/load。"""

    def __init__(self) -> None:
        """创建空记忆存储与同步游标。"""
        self._records: dict[str, list[MemoryRecord]] = {}
        self._history_seen: dict[str, int] = {}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MemoryStore":
        """从存档字典恢复记忆、同步游标与已见事件。"""
        records = data.get("records", {})
        if not isinstance(records, dict):
            raise ValueError("记忆存档 records 必须是对象")
        store = cls()
        for role_id, items in records.items():
            if not isinstance(items, list):
                raise ValueError(f"记忆存档角色记录必须是数组: {role_id}")
            for raw in items:
                if not isinstance(raw, dict):
                    raise ValueError(f"记忆存档记录必须是对象: {role_id}")
                record = MemoryRecord.from_dict(raw)
                if record.role_id != role_id:
                    raise ValueError(
                        f"记忆记录角色不匹配: {record.role_id} != {role_id}"
                    )
                store.add(record)
        history_seen = data.get("history_seen", {})
        if not isinstance(history_seen, dict):
            raise ValueError("记忆存档 history_seen 必须是对象")
        for role_id, value in history_seen.items():
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"记忆同步水位必须是非负整数: {role_id}")
            store._history_seen[str(role_id)] = value
        return store

    def add(self, record: MemoryRecord) -> None:
        """写入一条记录；同角色同 id 以最新内容替换。"""
        records = self._records.setdefault(record.role_id, [])
        for index, existing in enumerate(records):
            if existing.id == record.id:
                records[index] = copy.deepcopy(record)
                return
        records.append(copy.deepcopy(record))

    def get(self, role_id: str, record_id: str) -> MemoryRecord | None:
        """按 id 返回一条记录的独立副本；不存在时返回 None。"""
        for record in self._records.get(role_id, ()):
            if record.id == record_id:
                return copy.deepcopy(record)
        return None

    def set_history_seen(self, role_id: str, value: int) -> None:
        """记录已同步到的角色知识 seq；正常同步水位只前进不后退。"""
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("记忆同步水位必须是非负整数")
        self._history_seen[role_id] = max(self._history_seen.get(role_id, 0), value)

    def reset_history_seen(self, role_id: str, value: int) -> None:
        """记录流被单独恢复后重置水位，允许回退到当前历史最大 seq。"""
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("记忆同步水位必须是非负整数")
        self._history_seen[role_id] = value

    def history_seen(self, role_id: str) -> int:
        """返回已同步到的角色知识 seq。"""
        return self._history_seen.get(role_id, 0)

    def for_role(self, role_id: str) -> list[MemoryRecord]:
        """返回某角色记录的独立深拷贝。"""
        return copy.deepcopy(self._records.get(role_id, ()))

    def to_dict(self) -> dict[str, Any]:
        """序列化为存档字典。"""
        return {
            "records": {
                role_id: [record.to_dict() for record in records]
                for role_id, records in self._records.items()
            },
            "history_seen": dict(self._history_seen),
        }

    def save(self, path: str | Path) -> None:
        """原子写入 JSON 存档。"""
        atomic_write_json(path, self.to_dict())

    @classmethod
    def load(cls, path: str | Path) -> "MemoryStore":
        """读取 JSON 存档并校验基本形状。"""
        data = read_json(path, {})
        if not isinstance(data, dict):
            raise ValueError(f"记忆存档格式错误: {path}")
        return cls.from_dict(data)


__all__ = ["MemoryStore"]
