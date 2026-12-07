"""Role 记录存储实现：内存与 JSONL，只负责顺序保存和读取。"""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from conversation.role.types import Record

log = logging.getLogger(__name__)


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

    @property
    def latest_seq(self) -> int:
        """返回缓存中的末端序号。"""
        return self._records[-1].seq if self._records else 0

    def clear(self) -> None:
        """清空内存记录流。"""
        self._records.clear()


class JsonRecordStore:
    """JSONL 记录存储：追加写、偏移索引、尾部修复与按需 tail 读。

    全量读取时解析并缓存；索引文件记录每条记录的字节偏移，之后的
    `read(after_seq=...)` 只从对应位置向后解析。索引是可重建的读取加速器，
    记录文件仍是唯一权威。
    """

    def __init__(self, path: str | Path) -> None:
        """绑定记录文件与索引文件并创建父目录。"""
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._index_path = Path(str(self._path) + ".idx")
        self._cache: list[Record] | None = None
        self._signature: tuple[int, int] | None = None
        self._offsets: list[tuple[int, int, str]] | None = None
        self._indexed_size: int | None = None
        self._lock = threading.RLock()

    @property
    def latest_seq(self) -> int:
        """返回记录流末端序号；空流为 0。"""
        with self._lock:
            offsets = self._ensure_offsets()
            return offsets[-1][0] if offsets else 0

    def append(self, kind: str, data: Any) -> Record:
        """追加一条记录。"""
        return self.append_many([(kind, data)])[0]

    def append_many(self, items: Sequence[tuple[str, Any]]) -> list[Record]:
        """校验后追加写入记录文件与索引，不要求先加载全部历史。"""
        with self._lock:
            drafts = [_validate_item(kind, data) for kind, data in items]
            if not drafts:
                return []
            offsets = self._ensure_offsets()
            start = len(offsets)
            appended = [
                Record(start + index, kind, copy.deepcopy(data))
                for index, (kind, data) in enumerate(drafts, start=1)
            ]
            new_offsets = self._append_lines(appended)
            offsets.extend(new_offsets)
            if self._cache is not None:
                self._cache.extend(appended)
            return copy.deepcopy(appended)

    def read(
        self,
        *,
        after_seq: int = 0,
        limit: int | None = None,
        kind: str | None = None,
    ) -> list[Record]:
        """按序号升序读取；尾部与按种类读取都只解析命中记录。"""
        with self._lock:
            if limit is not None and limit <= 0:
                return []
            if after_seq <= 0:
                if kind is not None:
                    return self._read_kind(kind, limit)
                records = self._load()
                if limit is not None:
                    records = records[:limit]
                return copy.deepcopy(records)
            return self._read_tail(after_seq, limit, kind)

    def clear(self) -> None:
        """删除记录文件、索引与缓存；不存在时跳过。"""
        with self._lock:
            self._cache = []
            self._signature = None
            self._offsets = []
            self._indexed_size = 0
            if self._path.exists():
                self._path.unlink()
            if self._index_path.exists():
                self._index_path.unlink()

    def _ensure_offsets(self) -> list[tuple[int, int, str]]:
        """返回可用偏移表；缺失或过期时重建。"""
        if self._offsets is not None and self._index_valid():
            return self._offsets
        if self._load_index():
            if self._offsets is None:
                self._offsets = []
            return self._offsets
        self._load()
        if self._offsets is None:
            self._offsets = []
        return self._offsets

    def _index_valid(self) -> bool:
        """索引末端文件大小与文件签名必须与记录文件当前状态一致。"""
        if self._offsets is None or self._indexed_size is None:
            return False
        try:
            signature = self._file_signature()
        except OSError:
            return self._indexed_size == 0 and not self._offsets
        if signature[1] != self._indexed_size:
            return False
        return self._signature is None or signature == self._signature

    def _load_index(self) -> bool:
        """读取索引文件；损坏、缺种类或与记录大小不符时返回 False。"""
        if not self._index_path.exists():
            return False
        try:
            entries: list[tuple[int, int, str]] = []
            expected = 1
            final_size = 0
            previous_end: int | None = None
            for line in self._index_path.read_text(
                encoding="utf-8"
            ).splitlines():
                if not line.strip():
                    continue
                raw = json.loads(line)
                seq = raw.get("seq")
                offset = raw.get("offset")
                size = raw.get("size")
                record_kind = raw.get("kind")
                if (
                    isinstance(seq, bool)
                    or not isinstance(seq, int)
                    or seq != expected
                    or isinstance(offset, bool)
                    or not isinstance(offset, int)
                    or offset < 0
                    or isinstance(size, bool)
                    or not isinstance(size, int)
                    or size < offset
                    or not isinstance(record_kind, str)
                    or not record_kind
                    or (previous_end is not None and offset != previous_end)
                ):
                    return False
                entries.append((seq, offset, record_kind))
                final_size = size
                previous_end = size
                expected += 1
            if not self._path.exists():
                if entries:
                    return False
                self._offsets = []
                self._indexed_size = 0
                return True
            if self._path.stat().st_size != final_size:
                return False
            self._offsets = entries
            self._indexed_size = final_size
            self._signature = self._file_signature()
            # 索引可能来自另一个追加者；签名已刷新，旧缓存必须重新加载。
            self._cache = None
            return True
        except (OSError, ValueError, json.JSONDecodeError):
            return False

    def _load(self) -> list[Record]:
        """按文件签名复用缓存；否则全量解析并重建索引。"""
        if not self._path.exists():
            self._cache = []
            self._signature = None
            self._offsets = []
            self._indexed_size = 0
            if self._path.parent.exists():
                self._write_index([], 0)
            return self._cache
        signature = self._file_signature()
        if self._cache is not None and signature == self._signature:
            return self._cache
        raw_bytes = self._path.read_bytes()
        lines = raw_bytes.splitlines(keepends=True)
        records: list[Record] = []
        offsets: list[tuple[int, int, str]] = []
        offset = 0
        valid_bytes = 0
        for index, raw_line in enumerate(lines):
            line_number = index + 1
            is_last = index == len(lines) - 1
            if not raw_line.strip():
                valid_bytes += len(raw_line)
                offset += len(raw_line)
                continue
            if not raw_line.endswith(b"\n"):
                # 只有缺少换行的最后一行才视为崩溃留下的半行。
                if is_last:
                    break
                raise ValueError(
                    f"记录文件损坏: {self._path}:{line_number}"
                )
            try:
                line = raw_line.decode("utf-8")
                raw = json.loads(line, parse_constant=_reject_constant)
                record = _record_from_raw(
                    raw, len(records), line_number
                )
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(
                    f"记录文件损坏: {self._path}:{line_number}"
                ) from exc
            records.append(record)
            offsets.append((record.seq, offset, record.kind))
            offset += len(raw_line)
            valid_bytes += len(raw_line)
        if valid_bytes < len(raw_bytes):
            with self._path.open("r+b") as handle:
                handle.truncate(valid_bytes)
        self._cache = records
        self._signature = self._file_signature()
        self._offsets = offsets
        self._indexed_size = valid_bytes
        self._write_index(offsets, valid_bytes)
        return records

    def _read_tail(
        self,
        after_seq: int,
        limit: int | None,
        kind: str | None,
    ) -> list[Record]:
        """从索引偏移开始解析尾部；不触碰更早记录。"""
        offsets = self._ensure_offsets()
        position = _first_seq_after(offsets, after_seq)
        if position >= len(offsets):
            return []
        expected = after_seq + 1
        selected: list[Record] = []
        with self._path.open("rb") as handle:
            handle.seek(offsets[position][1])
            for raw_line in handle:
                if not raw_line.strip():
                    continue
                try:
                    raw = json.loads(
                        raw_line.decode("utf-8"),
                        parse_constant=_reject_constant,
                    )
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ValueError("记录尾部损坏") from exc
                if not isinstance(raw, dict):
                    raise ValueError("记录尾部形状错误")
                seq = raw.get("seq")
                if seq != expected:
                    raise ValueError("记录尾部序号不连续")
                record = _record_from_raw(raw, expected - 1, expected)
                if kind is None or record.kind == kind:
                    selected.append(record)
                    if limit is not None and len(selected) >= limit:
                        break
                expected += 1
        return copy.deepcopy(selected)

    def _read_kind(self, kind: str, limit: int | None) -> list[Record]:
        """按种类读取；索引可用时只解析命中的行。"""
        if self._cache is not None and self._cache_is_current():
            selected = [record for record in self._cache if record.kind == kind]
            if limit is not None:
                selected = selected[:limit]
            return copy.deepcopy(selected)
        offsets = self._ensure_offsets()
        if not self._path.exists():
            return []
        selected: list[Record] = []
        with self._path.open("rb") as handle:
            for seq, offset, record_kind in offsets:
                if record_kind != kind:
                    continue
                handle.seek(offset)
                raw_line = handle.readline()
                try:
                    raw = json.loads(
                        raw_line.decode("utf-8"),
                        parse_constant=_reject_constant,
                    )
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ValueError("记录种类读取损坏") from exc
                selected.append(_record_from_raw(raw, seq - 1, seq))
                if limit is not None and len(selected) >= limit:
                    break
        return copy.deepcopy(selected)

    def _cache_is_current(self) -> bool:
        """缓存签名必须与记录文件当前状态一致。"""
        if self._cache is None or self._signature is None:
            return False
        if not self._path.exists():
            return False
        return self._file_signature() == self._signature

    def _append_lines(
        self, records: Sequence[Record]
    ) -> list[tuple[int, int, str]]:
        """追加记录并同步索引；返回新记录的偏移。"""
        start = self._path.stat().st_size if self._path.exists() else 0
        payload = bytearray()
        offsets: list[tuple[int, int, str]] = []
        offset = start
        for record in records:
            line = {
                "seq": record.seq,
                "kind": record.kind,
                "data": record.data,
            }
            encoded = (
                json.dumps(line, ensure_ascii=False, allow_nan=False) + "\n"
            ).encode("utf-8")
            offsets.append((record.seq, offset, record.kind))
            payload.extend(encoded)
            offset += len(encoded)
        with self._path.open("ab") as handle:
            try:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            except OSError:
                # 尽力回卷已落盘前缀，保持批次全有或全无；活体状态已按
                # 失败回滚，不能让孤儿行在下次读取时复活成权威记录。
                try:
                    handle.truncate(start)
                    handle.flush()
                    os.fsync(handle.fileno())
                except OSError:
                    log.exception("记录追加回卷失败: %s", self._path)
                raise
        self._indexed_size = start + len(payload)
        self._signature = self._file_signature()
        try:
            self._append_index(offsets, self._indexed_size)
        except OSError:
            # 记录已 fsync 成功；索引只是派生加速器，失败时下次读取重建，
            # 不能把已落盘的记录伪装成追加失败。
            log.warning(
                "记录索引追加失败，将在下次读取时重建: %s",
                self._index_path,
                exc_info=True,
            )
            self._offsets = None
            self._indexed_size = None
            self._signature = None
            self._cache = None
        return offsets

    def _append_index(
        self, offsets: Sequence[tuple[int, int, str]], final_size: int
    ) -> None:
        """把新偏移追加到索引文件。"""
        with self._index_path.open(
            "a", encoding="utf-8", newline="\n"
        ) as handle:
            for position, (seq, offset, kind) in enumerate(offsets):
                size = (
                    offsets[position + 1][1]
                    if position + 1 < len(offsets)
                    else final_size
                )
                handle.write(
                    json.dumps(
                        {
                            "seq": seq,
                            "offset": offset,
                            "size": size,
                            "kind": kind,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            handle.flush()
            os.fsync(handle.fileno())

    def _write_index(
        self, offsets: Sequence[tuple[int, int, str]], final_size: int
    ) -> None:
        """全量重写索引文件（原子替换）。"""
        temp = self._index_path.with_suffix(
            self._index_path.suffix + ".tmp"
        )
        with temp.open("w", encoding="utf-8", newline="\n") as handle:
            for position, (seq, offset, kind) in enumerate(offsets):
                size = (
                    offsets[position + 1][1]
                    if position + 1 < len(offsets)
                    else final_size
                )
                handle.write(
                    json.dumps(
                        {
                            "seq": seq,
                            "offset": offset,
                            "size": size,
                            "kind": kind,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, self._index_path)

    def _file_signature(self) -> tuple[int, int]:
        """返回文件 (mtime_ns, size)，用于发现外部清空或改写。"""
        stat = self._path.stat()
        return (stat.st_mtime_ns, stat.st_size)


def _first_seq_after(
    offsets: Sequence[tuple[int, int, str]], after_seq: int
) -> int:
    """在偏移表中二分查找第一条 seq>after_seq 的位置。"""
    low, high = 0, len(offsets)
    while low < high:
        middle = (low + high) // 2
        if offsets[middle][0] <= after_seq:
            low = middle + 1
        else:
            high = middle
    return low


def _record_from_raw(raw: Any, index: int, line_number: int) -> Record:
    """校验一行记录形状与连续序号。"""
    if not isinstance(raw, dict) or set(raw) != {"seq", "kind", "data"}:
        raise ValueError(f"记录形状错误: 第 {line_number} 行")
    seq = raw["seq"]
    record_kind = raw["kind"]
    if (
        isinstance(seq, bool)
        or not isinstance(seq, int)
        or seq != index + 1
    ):
        raise ValueError(f"记录序号必须从 1 连续递增: 第 {line_number} 行")
    if not isinstance(record_kind, str) or not record_kind:
        raise ValueError(f"记录 kind 必须是非空字符串: 第 {line_number} 行")
    return Record(seq, record_kind, raw["data"])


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
