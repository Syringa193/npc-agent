"""Role 记录存储实现：内存与 JSONL，只负责顺序保存和读取。"""

from __future__ import annotations

import copy
import json
import logging
import os
import sqlite3
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from conversation.role.store.json_file import atomic_write_text, reject_constant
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
            Record(start + index, kind, data)
            for index, (kind, data, _) in enumerate(drafts, start=1)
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

    def replace_records(self, records: Sequence[Record]) -> None:
        """用给定序号与内容整体替换记录流，供宿主导入存档。"""
        normalized: list[Record] = []
        previous = 0
        for record in records:
            if not isinstance(record, Record):
                raise TypeError("replace_records 只接受 Record")
            if record.seq <= previous:
                raise ValueError("导入记录序号必须严格递增")
            kind, value, _ = _validate_item(record.kind, record.data)
            normalized.append(Record(record.seq, kind, value))
            previous = record.seq
        self._records = normalized

    def clear(self) -> None:
        """清空内存记录流。"""
        self._records.clear()


class JsonRecordStore:
    """JSONL 记录存储：追加写、提交标记日志、偏移索引与尾部修复。

    记录文件保存完整行；独立的提交标记日志按批次追加已确认的字节位置。
    追加时先 fsync 记录文件，再 fsync 标记日志；崩溃发生在标记更新前时，
    下次读取会回卷到最后一个完整标记，批次保持全有或全无。索引是可重建的
    读取加速器，记录文件仍是唯一权威。
    """

    def __init__(self, path: str | Path) -> None:
        """绑定记录文件、提交标记与索引文件并创建父目录。"""
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._index_path = Path(str(self._path) + ".idx")
        self._commit_path = Path(str(self._path) + ".commit")
        self._cache: list[Record] | None = None
        self._signature: tuple[int, int] | None = None
        self._offsets: list[tuple[int, int, str]] | None = None
        self._indexed_size: int | None = None
        self._commit_cache: int | None = None
        self._commit_signature: tuple[int, int] | None = None
        self._commit_valid_bytes = 0
        self._lock = threading.RLock()

    def append(self, kind: str, data: Any) -> Record:
        """追加一条记录。"""
        return self.append_many([(kind, data)])[0]

    def append_many(self, items: Sequence[tuple[str, Any]]) -> list[Record]:
        """校验后追加写入记录文件与索引，不要求先加载全部历史。"""
        with self._lock:
            drafts = [_validate_item(kind, data) for kind, data in items]
            if not drafts:
                return []
            self._ensure_committed_tail()
            offsets = self._ensure_offsets()
            start = len(offsets)
            appended = [
                Record(start + index, kind, data)
                for index, (kind, data, _) in enumerate(drafts, start=1)
            ]
            new_offsets = self._append_lines(
                [
                    (record, encoded)
                    for record, (_, _, encoded) in zip(appended, drafts)
                ]
            )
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
            self._ensure_committed_tail()
            if after_seq <= 0:
                if kind is not None:
                    return self._read_kind(kind, limit)
                records = self._load()
                if limit is not None:
                    records = records[:limit]
                return copy.deepcopy(records)
            return self._read_tail(after_seq, limit, kind)

    @property
    def latest_seq(self) -> int:
        """返回记录流末端序号；空流为 0。"""
        with self._lock:
            offsets = self._ensure_offsets()
            return offsets[-1][0] if offsets else 0

    def clear(self) -> None:
        """删除记录文件、提交标记、索引与缓存；不存在时跳过。"""
        with self._lock:
            self._cache = []
            self._signature = None
            self._offsets = []
            self._indexed_size = 0
            self._commit_cache = None
            self._commit_signature = None
            self._commit_valid_bytes = 0
            for path in (self._path, self._index_path, self._commit_path):
                if path.exists():
                    path.unlink()

    def _ensure_committed_tail(self) -> None:
        """按提交标记回卷未确认的尾部批次；非空文件缺少标记即视为损坏。"""
        committed = self._read_commit_size()
        if committed is None:
            if self._path.exists() and self._path.stat().st_size:
                raise ValueError(f"记录文件缺少提交标记: {self._path}")
            return
        size = self._path.stat().st_size if self._path.exists() else 0
        if size < committed:
            raise ValueError(
                f"记录文件短于提交标记: {self._path}"
            )
        if size == committed:
            return
        with self._path.open("r+b") as handle:
            handle.truncate(committed)
            handle.flush()
            os.fsync(handle.fileno())
        self._cache = None
        self._signature = None
        self._offsets = None
        self._indexed_size = None

    def _read_commit_size(self) -> int | None:
        """读取提交标记日志的最后已确认位置；缺失返回 None。"""
        if not self._commit_path.exists():
            self._commit_cache = None
            self._commit_signature = None
            self._commit_valid_bytes = 0
            return None
        signature = self._file_signature_at(self._commit_path)
        if (
            self._commit_cache is not None
            and signature == self._commit_signature
        ):
            return self._commit_cache
        raw_bytes = self._commit_path.read_bytes()
        committed: int | None = None
        valid_bytes = 0
        end = len(raw_bytes)
        newline = raw_bytes.rfind(b"\n")
        if newline < 0:
            end = 0
        else:
            end = newline + 1
        while end > 0:
            start = raw_bytes.rfind(b"\n", 0, end - 1) + 1
            raw_line = raw_bytes[start:end]
            if raw_line.strip():
                try:
                    raw = json.loads(
                        raw_line.decode("utf-8"),
                        parse_constant=reject_constant,
                    )
                except (
                    UnicodeDecodeError,
                    json.JSONDecodeError,
                ) as exc:
                    raise ValueError(
                        f"记录提交标记损坏: {self._commit_path}"
                    ) from exc
                if (
                    not isinstance(raw, dict)
                    or set(raw) != {"bytes"}
                    or isinstance(raw["bytes"], bool)
                    or not isinstance(raw["bytes"], int)
                    or raw["bytes"] < 0
                ):
                    raise ValueError(
                        f"记录提交标记损坏: {self._commit_path}"
                    )
                committed = raw["bytes"]
                valid_bytes = end
                break
            end = start
        if committed is None:
            committed = 0
            valid_bytes = 0
        self._commit_cache = committed
        self._commit_signature = signature
        self._commit_valid_bytes = valid_bytes
        return committed

    def _write_commit_size(self, size: int) -> None:
        """追加一条提交标记并 fsync；torn 尾部在下次读取时被忽略。"""
        previous = self._read_commit_size()
        if previous is None:
            previous_bytes = 0
        else:
            previous_bytes = self._commit_valid_bytes
        if self._commit_path.exists():
            current = self._commit_path.stat().st_size
            if current > previous_bytes:
                with self._commit_path.open("r+b") as handle:
                    handle.truncate(previous_bytes)
                    handle.flush()
        line = json.dumps({"bytes": size}, ensure_ascii=False) + "\n"
        with self._commit_path.open("ab") as handle:
            try:
                handle.write(line.encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            except OSError:
                handle.truncate(previous_bytes)
                handle.flush()
                self._commit_cache = previous
                self._commit_signature = (
                    self._file_signature_at(self._commit_path)
                    if self._commit_path.exists()
                    else None
                )
                self._commit_valid_bytes = previous_bytes
                raise
        self._commit_cache = size
        self._commit_signature = self._file_signature_at(
            self._commit_path
        )
        self._commit_valid_bytes = previous_bytes + len(line.encode("utf-8"))

    @staticmethod
    def _file_signature_at(path: Path) -> tuple[int, int]:
        """返回任意文件 (mtime_ns, size)。"""
        stat = path.stat()
        return (stat.st_mtime_ns, stat.st_size)

    def _ensure_commit_marker(self, size: int) -> None:
        """首次追加时建立提交标记；非空文件没有标记视为损坏。"""
        committed = self._read_commit_size()
        if committed is None:
            if size:
                raise ValueError(f"记录文件缺少提交标记: {self._path}")
            atomic_write_text(
                self._commit_path,
                json.dumps({"bytes": size}, ensure_ascii=False) + "\n",
            )
            self._read_commit_size()
            return
        if committed != size:
            raise ValueError(
                f"记录提交标记与文件末端不一致: {self._path}"
            )

    def _ensure_offsets(self) -> list[tuple[int, int, str]]:
        """返回可用偏移表；缺失或过期时重建。"""
        self._ensure_committed_tail()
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
                raw = json.loads(line, parse_constant=reject_constant)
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
            committed = self._read_commit_size()
            if committed is not None and committed > valid_bytes:
                raise ValueError(
                    f"提交标记内存在未完成的记录行: {self._path}"
                )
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
                        parse_constant=reject_constant,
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
                        parse_constant=reject_constant,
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
        self, items: Sequence[tuple[Record, str]]
    ) -> list[tuple[int, int, str]]:
        """追加记录、更新提交标记并同步索引；数据 JSON 只编码一次。"""
        start = self._path.stat().st_size if self._path.exists() else 0
        self._ensure_commit_marker(start)
        payload = bytearray()
        offsets: list[tuple[int, int, str]] = []
        offset = start
        for record, data_json in items:
            prefix = json.dumps(
                {"seq": record.seq, "kind": record.kind},
                ensure_ascii=False,
                allow_nan=False,
            )
            encoded = (
                prefix[:-1] + ', "data": ' + data_json + "}\n"
            ).encode("utf-8")
            offsets.append((record.seq, offset, record.kind))
            payload.extend(encoded)
            offset += len(encoded)
        final_size = start + len(payload)
        with self._path.open("ab") as handle:
            try:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            except OSError:
                # 尽力回卷已落盘前缀，保持批次全有或全无；活体状态已按
                # 失败回滚，不能让孤儿行在下次读取时复活成权威记录。
                self._rollback_to(handle, start)
                raise
        try:
            self._write_commit_size(final_size)
        except Exception:
            with self._path.open("r+b") as handle:
                self._rollback_to(handle, start)
            raise
        self._indexed_size = final_size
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

    @staticmethod
    def _rollback_to(handle: Any, size: int) -> None:
        """把已打开的记录文件回卷到批次起点并同步。"""
        try:
            handle.truncate(size)
            handle.flush()
            os.fsync(handle.fileno())
        except OSError:
            log.exception("记录追加回卷失败")

    @staticmethod
    def _index_lines(
        offsets: Sequence[tuple[int, int, str]], final_size: int
    ):
        """生成索引行；每条记录的范围由下一条起点或文件末端确定。"""
        for position, (seq, offset, kind) in enumerate(offsets):
            size = (
                offsets[position + 1][1]
                if position + 1 < len(offsets)
                else final_size
            )
            yield (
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

    def _append_index(
        self, offsets: Sequence[tuple[int, int, str]], final_size: int
    ) -> None:
        """把新偏移追加到索引文件。

        索引是可重建的派生加速器，追加后只 flush 不 fsync；崩溃丢失末尾
        索引行时文件大小校验会判定索引过期并重建，记录流仍是权威。
        """
        with self._index_path.open(
            "a", encoding="utf-8", newline="\n"
        ) as handle:
            handle.writelines(self._index_lines(offsets, final_size))
            handle.flush()

    def _write_index(
        self, offsets: Sequence[tuple[int, int, str]], final_size: int
    ) -> None:
        """全量重写索引文件（原子替换）。"""
        temp = self._index_path.with_suffix(
            self._index_path.suffix + ".tmp"
        )
        with temp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.writelines(self._index_lines(offsets, final_size))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, self._index_path)

    def _file_signature(self) -> tuple[int, int]:
        """返回文件 (mtime_ns, size)，用于发现外部清空或改写。"""
        stat = self._path.stat()
        return (stat.st_mtime_ns, stat.st_size)


class SqliteRecordStore:
    """SQLite WAL 记录存储：单事务原子批次、按序号/种类快速读取。

    WAL 与较宽松的同步级别让正常提交不必每次 fsync，但一个 `append_many`
    批次始终在同一个事务中提交，掉电不会留下前缀记录。与 JSONL 后端一样，
    存储实例由单进程持有；跨进程共享同一数据库不在核心保证范围内。
    """

    _SCHEMA = (
        "CREATE TABLE IF NOT EXISTS records ("
        "seq INTEGER PRIMARY KEY, "
        "kind TEXT NOT NULL, "
        "data TEXT NOT NULL"
        ");"
        "CREATE INDEX IF NOT EXISTS records_kind_seq "
        "ON records(kind, seq);"
    )
    _SYNCHRONOUS = frozenset({"FULL", "NORMAL"})

    def __init__(
        self, path: str | Path, *, synchronous: str = "NORMAL"
    ) -> None:
        """创建数据库、WAL 设置与记录表；同步级别只接受 FULL/NORMAL。"""
        level = str(synchronous).upper()
        if level not in self._SYNCHRONOUS:
            raise ValueError("SQLite synchronous 只允许 FULL 或 NORMAL")
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection: sqlite3.Connection | None = sqlite3.connect(
            str(self._path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        with self._lock:
            self._connection.execute("PRAGMA journal_mode=WAL")
            self._connection.execute(f"PRAGMA synchronous={level}")
            self._connection.execute("PRAGMA busy_timeout=30000")
            self._connection.executescript(self._SCHEMA)

    def append(self, kind: str, data: Any) -> Record:
        """追加一条记录。"""
        return self.append_many([(kind, data)])[0]

    def append_many(self, items: Sequence[tuple[str, Any]]) -> list[Record]:
        """在同一事务中校验并追加整批记录，失败时不留前缀。"""
        drafts = [_validate_item(kind, data) for kind, data in items]
        if not drafts:
            return []
        with self._lock:
            connection = self._ensure_open()
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT COALESCE(MAX(seq), 0) FROM records"
                ).fetchone()
                start = int(row[0])
                records = [
                    Record(start + index, kind, value)
                    for index, (kind, value, _) in enumerate(drafts, start=1)
                ]
                connection.executemany(
                    "INSERT INTO records(seq, kind, data) VALUES(?, ?, ?)",
                    [
                        (record.seq, record.kind, encoded)
                        for record, (_, _, encoded) in zip(records, drafts)
                    ],
                )
                connection.execute("COMMIT")
            except Exception:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    log.exception("SQLite 批次回滚失败: %s", self._path)
                raise
            return copy.deepcopy(records)

    def read(
        self,
        *,
        after_seq: int = 0,
        limit: int | None = None,
        kind: str | None = None,
    ) -> list[Record]:
        """按序号升序读取，可按种类过滤与限额。"""
        if limit is not None and limit <= 0:
            return []
        clauses = ["seq > ?"]
        parameters: list[Any] = [after_seq]
        if kind is not None:
            clauses.append("kind = ?")
            parameters.append(kind)
        sql = (
            "SELECT seq, kind, data FROM records WHERE "
            + " AND ".join(clauses)
            + " ORDER BY seq"
        )
        if limit is not None:
            sql += " LIMIT ?"
            parameters.append(limit)
        with self._lock:
            connection = self._ensure_open()
            rows = connection.execute(sql, parameters).fetchall()
        return [self._decode_row(row) for row in rows]

    @property
    def latest_seq(self) -> int:
        """返回记录流末端序号；空库为 0。"""
        with self._lock:
            connection = self._ensure_open()
            row = connection.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM records"
            ).fetchone()
            return int(row[0])

    def replace_records(self, records: Sequence[Record]) -> None:
        """在单事务中用给定序号与内容整体替换记录流。"""
        rows: list[tuple[int, str, str]] = []
        previous = 0
        for record in records:
            if not isinstance(record, Record):
                raise TypeError("replace_records 只接受 Record")
            if record.seq <= previous:
                raise ValueError("导入记录序号必须严格递增")
            kind, _, encoded = _validate_item(record.kind, record.data)
            rows.append((record.seq, kind, encoded))
            previous = record.seq
        with self._lock:
            connection = self._ensure_open()
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute("DELETE FROM records")
                connection.executemany(
                    "INSERT INTO records(seq, kind, data) VALUES(?, ?, ?)",
                    rows,
                )
                connection.execute("COMMIT")
            except Exception:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    log.exception("SQLite 导入回滚失败: %s", self._path)
                raise

    def clear(self) -> None:
        """清空全部记录，下一次追加重新从序号 1 开始。"""
        with self._lock:
            connection = self._ensure_open()
            connection.execute("DELETE FROM records")

    def close(self) -> None:
        """关闭数据库连接；重复调用幂等。"""
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None

    def _ensure_open(self) -> sqlite3.Connection:
        """返回打开的连接；关闭后继续使用按运行时错误拒绝。"""
        if self._connection is None:
            raise RuntimeError("SQLite 记录存储已关闭")
        return self._connection

    @staticmethod
    def _decode_row(row: tuple[Any, Any, Any]) -> Record:
        """校验数据库行并解码开放数据。"""
        seq, record_kind, encoded = row
        if (
            isinstance(seq, bool)
            or not isinstance(seq, int)
            or seq <= 0
            or not isinstance(record_kind, str)
            or not record_kind
            or not isinstance(encoded, str)
        ):
            raise ValueError("SQLite 记录行形状错误")
        try:
            data = json.loads(encoded, parse_constant=reject_constant)
        except json.JSONDecodeError as exc:
            raise ValueError("SQLite 记录数据损坏") from exc
        return Record(seq, record_kind, data)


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


def _validate_item(kind: str, data: Any) -> tuple[str, Any, str]:
    """校验记录标签与 JSON 兼容性，返回独立数据副本与已编码数据。"""
    if not isinstance(kind, str) or not kind:
        raise ValueError("记录 kind 必须是非空字符串")
    try:
        encoded = json.dumps(data, ensure_ascii=False, allow_nan=False)
        value = json.loads(encoded, parse_constant=reject_constant)
    except (TypeError, ValueError) as exc:
        raise ValueError("记录 data 必须可 JSON 序列化") from exc
    return kind, value, encoded


__all__ = [
    "JsonRecordStore",
    "MemoryRecordStore",
    "SqliteRecordStore",
]
