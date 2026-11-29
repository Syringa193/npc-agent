"""Role 记录存储实现：内存与原子 JSONL，只负责顺序保存和读取。"""

from __future__ import annotations

import copy
import json
import os
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from conversation.role.types import Record


class MemoryRecordStore:
    """内存记录存储，语义与 JSON 实现一致。"""

    def __init__(self) -> None:
        """创建空记录流。"""
        self._records: list[Record] = []

    def append(self, kind: str, data: Any) -> Record:
        """追加一条记录。"""
        return self.append_many([(kind, data)])[0]

    def append_many(self, items: Sequence[tuple[str, Any]]) -> list[Record]:
        """校验并追加一批记录。"""
        drafts = [_validate_item(kind, data) for kind, data in items]
        start = len(self._records)
        records = [
            Record(start + index, kind, copy.deepcopy(data))
            for index, (kind, data) in enumerate(drafts, start=1)
        ]
        self._records.extend(records)
        return copy.deepcopy(records)

    def clear(self) -> None:
        """清空内存记录流。"""
        self._records.clear()

    def read(
        self,
        *,
        after_seq: int = 0,
        limit: int | None = None,
        kind: str | None = None,
    ) -> list[Record]:
        """返回顺序记录的快照。"""
        if limit is not None and limit <= 0:
            return []
        records = [
            record
            for record in self._records
            if record.seq > after_seq and (kind is None or record.kind == kind)
        ]
        if limit is not None:
            records = records[:limit]
        return copy.deepcopy(records)


class JsonRecordStore:
    """JSONL 文件记录存储；整批追加通过原子替换保证旧文件不被破坏。"""

    def __init__(self, path: str | Path) -> None:
        """绑定记录文件并创建父目录。"""
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def append(self, kind: str, data: Any) -> Record:
        """追加一条记录。"""
        return self.append_many([(kind, data)])[0]

    def append_many(self, items: Sequence[tuple[str, Any]]) -> list[Record]:
        """校验批次后原子写入完整记录流。"""
        drafts = [_validate_item(kind, data) for kind, data in items]
        if not drafts:
            return []
        records = self.read()
        start = len(records)
        appended = [
            Record(start + index, kind, copy.deepcopy(data))
            for index, (kind, data) in enumerate(drafts, start=1)
        ]
        self._write(records + appended)
        return copy.deepcopy(appended)

    def clear(self) -> None:
        """删除记录文件；不存在时跳过。"""
        if self._path.exists():
            self._path.unlink()

    def read(
        self,
        *,
        after_seq: int = 0,
        limit: int | None = None,
        kind: str | None = None,
    ) -> list[Record]:
        """读取并严格校验连续序号。"""
        if limit is not None and limit <= 0:
            return []
        if not self._path.exists():
            return []
        records: list[Record] = []
        with self._path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    raw = json.loads(line, parse_constant=_reject_constant)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"记录文件损坏: {self._path}:{line_number}"
                    ) from exc
                if not isinstance(raw, dict) or set(raw) != {"seq", "kind", "data"}:
                    raise ValueError(
                        f"记录形状错误: {self._path}:{line_number}"
                    )
                seq = raw["seq"]
                record_kind = raw["kind"]
                if (
                    isinstance(seq, bool)
                    or not isinstance(seq, int)
                    or seq != len(records) + 1
                ):
                    raise ValueError(
                        f"记录序号必须从 1 连续递增: {self._path}:{line_number}"
                    )
                if not isinstance(record_kind, str) or not record_kind:
                    raise ValueError(
                        f"记录 kind 必须是非空字符串: {self._path}:{line_number}"
                    )
                records.append(Record(seq, record_kind, raw["data"]))
        selected = [
            record
            for record in records
            if record.seq > after_seq and (kind is None or record.kind == kind)
        ]
        if limit is not None:
            selected = selected[:limit]
        return copy.deepcopy(selected)

    def _write(self, records: Sequence[Record]) -> None:
        """原子替换记录文件。"""
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{self._path.name}.",
            suffix=".tmp",
            dir=self._path.parent,
        )
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                for record in records:
                    line = {
                        "seq": record.seq,
                        "kind": record.kind,
                        "data": record.data,
                    }
                    handle.write(
                        json.dumps(line, ensure_ascii=False, allow_nan=False) + "\n"
                    )
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self._path)
        finally:
            if temp_path.exists():
                temp_path.unlink()


def _validate_item(kind: str, data: Any) -> tuple[str, Any]:
    """校验记录标签与 JSON 兼容性，并返回独立数据副本。"""
    if not isinstance(kind, str) or not kind:
        raise ValueError("记录 kind 必须是非空字符串")
    try:
        normalized = json.dumps(data, ensure_ascii=False, allow_nan=False)
        value = json.loads(normalized, parse_constant=_reject_constant)
    except (TypeError, ValueError) as exc:
        raise ValueError("记录 data 必须可 JSON 序列化") from exc
    return kind, value


def _reject_constant(value: str) -> None:
    """拒绝 JSON 非有限数字字面量。"""
    raise ValueError(f"记录包含非有限 JSON 数字: {value}")


__all__ = ["JsonRecordStore", "MemoryRecordStore"]
