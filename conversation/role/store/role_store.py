"""角色记录仓储：编码/解码、首次打开、状态重放与历史重建。

RoleStore 只处理角色记录的稳定形状：card 与 history 固定，configs 是开放的
可选配置袋。它返回 RoleState 或已提交历史，不持有活 Role，也不执行字段校验；
具体角色状态与原子事务仍由 Role/services 负责。

检查点是从记录流派生的增量日志：基帧保存完整 card/config/history，后续帧只
追加新增历史；帧间用链式摘要校验。日志相对基帧翻倍时压缩成新基帧。检查点只
用于加快重放，随时可由记录流重建，不属于角色的权威记录。日志缺失、损坏、
水位或锚点不符时整体回退到全量重放。
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from conversation.role.store.json_file import (
    atomic_write_text,
    compact_json,
    reject_constant,
)
from conversation.role.types import (
    HistoryEntry,
    Record,
    RoleCard,
    RoleState,
    RoleUpdate,
)

if TYPE_CHECKING:
    from conversation.role.protocols import StoreProtocol

CHECKPOINT_INTERVAL = 200
_CHECKPOINT_BASE_BYTES = 256 * 1024
_CHECKPOINT_FRAMES = 256
_REPLAY_KINDS = frozenset({"role_opened", "role_snapshot", "msg_append"})


# -- 检查点索引 ------------------------------------------------------------


@dataclass(frozen=True)
class _CheckpointState:
    """当前检查点日志的内存索引：前缀、链式摘要与文件位置。"""

    count: int
    head_digest: str
    tail_digest: str
    tail_seq: int
    chain: str
    base_bytes: int
    file_size: int
    frames: int


class RoleStore:
    """角色状态记录的唯一编码与重放入口。"""

    def __init__(
        self,
        records: StoreProtocol,
        *,
        checkpoint_interval: int = CHECKPOINT_INTERVAL,
        checkpoint_dir: str | Path | None = None,
        async_checkpoints: bool = False,
    ) -> None:
        """绑定通用记录存储、侧车目录、检查点间隔与可选异步写。"""
        self._records = records
        self._checkpoint_interval = max(1, int(checkpoint_interval))
        self._checkpoint_dir = (
            Path(checkpoint_dir) if checkpoint_dir is not None else None
        )
        self._pending: dict[str, int] = {}
        self._checkpoint_cache: dict[str, _CheckpointState] = {}
        self._checkpoint_lock = threading.RLock()
        self._checkpoint_executor = (
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="role-checkpoint")
            if async_checkpoints
            else None
        )
        self._checkpoint_futures: list[Future] = []

    def load(
        self,
        role_id: str,
        card: RoleCard,
        configs: dict[str, Any],
        *,
        ensure_open: bool = True,
    ) -> RoleState:
        """从最新派生检查点重放尾部记录；首次打开时写入初始快照。"""
        projection = _Projection(copy.deepcopy(card), copy.deepcopy(configs))
        checkpoint = self._read_checkpoint(role_id)
        if checkpoint is not None:
            try:
                projection.apply_checkpoint(checkpoint)
            except (KeyError, TypeError, ValueError):
                logging.getLogger(__name__).warning(
                    "角色检查点损坏，回退全量重放: %s", role_id
                )
                checkpoint = None
                projection = _Projection(
                    copy.deepcopy(card), copy.deepcopy(configs)
                )
                self._checkpoint_cache.pop(role_id, None)
        if checkpoint is not None:
            # 检查点内容覆盖到 record_seq（锚点已校验未变），从流末端快进，
            # 不活跃角色重开不必解析 last_seq 之后其他角色的全部记录。
            role_records = [
                record
                for record in self._records.read(
                    after_seq=int(checkpoint["record_seq"])
                )
                if self._belongs(record, role_id)
                and record.kind in _REPLAY_KINDS
            ]
        else:
            role_records = [
                record
                for record in self._records.read()
                if self._belongs(record, role_id)
                and record.kind in _REPLAY_KINDS
            ]
            if ensure_open and not role_records:
                role_records = [
                    self._records.append(
                        "role_opened",
                        self._snapshot_data(role_id, card, configs),
                    )
                ]
        for record in role_records:
            projection.apply(record)
        self._pending[role_id] = len(role_records)
        state = projection.freeze()
        if self._checkpoint_due(role_records):
            self.checkpoint_if_due(
                role_id,
                card=state.card,
                configs=state.configs,
                history=state.history,
                last_seq=state.last_seq,
            )
        return state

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
        self._pending[role_id] = self._pending.get(role_id, 0) + len(history)
        return tuple(
            replace(copy.deepcopy(entry), seq=records[history_start + index].seq)
            for index, entry in enumerate(history)
        )

    def records(self, role_id: str) -> list[Record]:
        """返回属于指定角色的权威记录；派生检查点是侧车文件，不在记录流。"""
        return [
            record
            for record in self._records.read()
            if self._belongs(record, role_id)
        ]

    # -- 检查点管理 ------------------------------------------------------
    def checkpoint_due(self, role_id: str) -> bool:
        """判断角色累计新增记录是否达到检查点间隔。"""
        return (
            self._checkpoint_dir is not None
            and self._pending.get(role_id, 0) >= self._checkpoint_interval
        )

    def checkpoint_if_due(
        self,
        role_id: str,
        *,
        card: RoleCard,
        configs: dict[str, Any],
        history: tuple[HistoryEntry, ...],
        last_seq: int,
        force: bool = False,
    ) -> bool:
        """达到间隔或 force 时写派生检查点；失败只记日志。"""
        if self._checkpoint_dir is None:
            return False
        if not force and not self.checkpoint_due(role_id):
            return False
        try:
            if self._checkpoint_executor is not None and not force:
                self._schedule_checkpoint(
                    role_id,
                    card=card,
                    configs=configs,
                    history=history,
                    last_seq=last_seq,
                )
            else:
                self.flush_checkpoints()
                self.checkpoint(
                    role_id,
                    card=card,
                    configs=configs,
                    history=history,
                    last_seq=last_seq,
                )
        except Exception:
            logging.getLogger(__name__).exception(
                "角色检查点写入失败: %s", role_id
            )
            return False
        self._pending[role_id] = 0
        return True

    def checkpoint(
        self,
        role_id: str,
        *,
        card: RoleCard,
        configs: dict[str, Any],
        history: tuple[HistoryEntry, ...],
        last_seq: int,
    ) -> bool:
        """增量追加派生检查点；不写权威记录流。"""
        if self._checkpoint_dir is None:
            return False
        self.flush_checkpoints()
        return self._write_checkpoint(
            role_id,
            card,
            configs,
            tuple(history),
            last_seq,
        )

    def flush_checkpoints(self) -> None:
        """等待已提交的异步检查点写落地；单 worker 保证后写不会先完成。"""
        futures = list(self._checkpoint_futures)
        for future in futures:
            try:
                future.result()
            except Exception:
                logging.getLogger(__name__).exception(
                    "角色检查点异步写入失败"
                )
        self._checkpoint_futures.clear()

    def close_checkpoints(self) -> None:
        """等待异步写并关闭线程池；宿主关闭时调用。"""
        self.flush_checkpoints()
        if self._checkpoint_executor is not None:
            self._checkpoint_executor.shutdown(wait=True)
            self._checkpoint_executor = None

    # -- 检查点内部实现 --------------------------------------------------
    def _schedule_checkpoint(
        self,
        role_id: str,
        *,
        card: RoleCard,
        configs: dict[str, Any],
        history: tuple[HistoryEntry, ...],
        last_seq: int,
    ) -> None:
        """在单线程池中异步写检查点；调用方传入不可变快照。"""
        executor = self._checkpoint_executor
        if executor is None:
            return
        future = executor.submit(
            self._write_checkpoint,
            role_id,
            copy.deepcopy(card),
            copy.deepcopy(configs),
            tuple(history),
            last_seq,
        )
        self._checkpoint_futures = [
            item for item in self._checkpoint_futures if not item.done()
        ]
        self._checkpoint_futures.append(future)

    def _write_checkpoint(
        self,
        role_id: str,
        card: RoleCard,
        configs: dict[str, Any],
        history: tuple[HistoryEntry, ...],
        last_seq: int,
    ) -> bool:
        """在锁内选择增量追加或完整重写；失败时不更新内存索引。"""
        if self._checkpoint_dir is None:
            return False
        with self._checkpoint_lock:
            state = self._checkpoint_cache.get(role_id)
            if state is None or not self._prefix_matches(state, history):
                self._write_checkpoint_base(
                    role_id, card, configs, history, last_seq
                )
                return True
            self._append_checkpoint(
                role_id, card, configs, history, last_seq, state
            )
            return True

    def _prefix_matches(
        self,
        state: _CheckpointState,
        history: tuple[HistoryEntry, ...],
    ) -> bool:
        """检查新历史是否在已有检查点前缀上继续；只抽样首尾以保持 O(1)。"""
        if state.count == 0:
            return True
        if len(history) < state.count:
            return False
        head = history[0]
        tail = history[state.count - 1]
        return (
            tail.seq == state.tail_seq
            and self._entry_digest(head) == state.head_digest
            and self._entry_digest(tail) == state.tail_digest
        )

    def _write_checkpoint_base(
        self,
        role_id: str,
        card: RoleCard,
        configs: dict[str, Any],
        history: tuple[HistoryEntry, ...],
        last_seq: int,
    ) -> None:
        """原子重写一个包含完整历史的基帧，并重置增量索引。"""
        entries = [self._checkpoint_entry(entry) for entry in history]
        frame = self._build_checkpoint_frame(
            role_id,
            previous_chain="",
            count=len(entries),
            entries=entries,
            card=card,
            configs=configs,
            last_seq=last_seq,
            record_seq=self._checkpoint_record_seq(),
        )
        text = compact_json(frame) + "\n"
        path = self._checkpoint_path(role_id)
        try:
            atomic_write_text(path, text)
            size = path.stat().st_size
            state = self._state_from_frame(
                frame,
                history=history,
                base_bytes=size,
                file_size=size,
                frames=1,
            )
        except Exception:
            self._checkpoint_cache.pop(role_id, None)
            raise
        self._checkpoint_cache[role_id] = state

    def _append_checkpoint(
        self,
        role_id: str,
        card: RoleCard,
        configs: dict[str, Any],
        history: tuple[HistoryEntry, ...],
        last_seq: int,
        state: _CheckpointState,
    ) -> None:
        """向检查点日志追加只含新增历史的帧；必要时做几何 compaction。"""
        path = self._checkpoint_path(role_id)
        size = path.stat().st_size if path.exists() else 0
        if size < state.file_size:
            self._write_checkpoint_base(
                role_id, card, configs, history, last_seq
            )
            return
        if size > state.file_size:
            with path.open("r+b") as handle:
                handle.truncate(state.file_size)
                handle.flush()
            size = state.file_size
        entries = [
            self._checkpoint_entry(entry)
            for entry in history[state.count :]
        ]
        frame = self._build_checkpoint_frame(
            role_id,
            previous_chain=state.chain,
            count=len(history),
            entries=entries,
            card=card,
            configs=configs,
            last_seq=last_seq,
            record_seq=self._checkpoint_record_seq(),
        )
        line = compact_json(frame) + "\n"
        start = size
        with path.open("ab") as handle:
            try:
                handle.write(line.encode("utf-8"))
                handle.flush()
            except OSError:
                handle.truncate(start)
                handle.flush()
                raise
        new_state = self._state_from_frame(
            frame,
            history=history,
            base_bytes=state.base_bytes,
            file_size=start + len(line.encode("utf-8")),
            frames=state.frames + 1,
        )
        self._checkpoint_cache[role_id] = new_state
        if self._compaction_due(new_state):
            try:
                self._write_checkpoint_base(
                    role_id, card, configs, history, last_seq
                )
            except Exception:
                logging.getLogger(__name__).warning(
                    "检查点日志压缩失败，保留增量帧: %s",
                    role_id,
                    exc_info=True,
                )

    def _build_checkpoint_frame(
        self,
        role_id: str,
        *,
        previous_chain: str,
        count: int,
        entries: list[dict[str, Any]],
        card: RoleCard,
        configs: dict[str, Any],
        last_seq: int,
        record_seq: int,
    ) -> dict[str, Any]:
        """构建一帧检查点数据，并用前一帧摘要形成链。"""
        anchor = self._record_anchor(record_seq)
        if record_seq > 0 and anchor is None:
            raise ValueError("检查点锚点记录不存在")
        frame = {
            "format": "checkpoint-log-v1",
            "role_id": role_id,
            "count": int(count),
            "last_seq": int(last_seq),
            "record_seq": int(record_seq),
            "anchor": anchor,
            "card": asdict(card),
            "configs": copy.deepcopy(configs),
            "entries": entries,
        }
        frame["chain"] = self._frame_chain(previous_chain, frame)
        return frame

    def _state_from_frame(
        self,
        frame: dict[str, Any],
        *,
        history: tuple[HistoryEntry, ...],
        base_bytes: int,
        file_size: int,
        frames: int,
    ) -> _CheckpointState:
        """从帧与完整历史生成内存索引。"""
        return _CheckpointState(
            count=len(history),
            head_digest=self._entry_digest(history[0]) if history else "",
            tail_digest=self._entry_digest(history[-1]) if history else "",
            tail_seq=history[-1].seq if history else 0,
            chain=str(frame["chain"]),
            base_bytes=base_bytes,
            file_size=file_size,
            frames=frames,
        )

    def _checkpoint_record_seq(self) -> int:
        """返回当前记录流末端序号，并要求其锚点可读取。"""
        record_seq = self._latest_seq()
        if record_seq > 0 and self._record_anchor(record_seq) is None:
            raise ValueError("检查点锚点记录不存在")
        return record_seq

    def _compaction_due(self, state: _CheckpointState) -> bool:
        """帧数过多或日志相对基帧翻倍时重写为单个基帧。"""
        return (
            state.frames >= _CHECKPOINT_FRAMES
            or state.file_size
            > max(_CHECKPOINT_BASE_BYTES, state.base_bytes * 2)
        )

    @staticmethod
    def _frame_chain(
        previous_chain: str, frame: dict[str, Any]
    ) -> str:
        """对帧内容与前链做稳定摘要，读取时逐帧校验。"""
        body = {key: value for key, value in frame.items() if key != "chain"}
        payload = compact_json(body, sort_keys=True, default=str)
        return hashlib.sha1(
            (previous_chain + "\0" + payload).encode("utf-8")
        ).hexdigest()

    @staticmethod
    def _entry_digest(entry: HistoryEntry) -> str:
        """返回单条历史条目的稳定摘要。"""
        payload = compact_json(
            RoleStore._checkpoint_entry(entry),
            sort_keys=True,
            default=str,
        )
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()

    def _read_checkpoint(self, role_id: str) -> dict[str, Any] | None:
        """在检查点锁内读取日志，避免与异步追加/压缩交错。"""
        with self._checkpoint_lock:
            return self._read_checkpoint_locked(role_id)

    def _read_checkpoint_locked(
        self, role_id: str
    ) -> dict[str, Any] | None:
        """读取并校验检查点日志；任何不一致都回退全量重放。"""
        if self._checkpoint_dir is None:
            return None
        path = self._checkpoint_path(role_id)
        try:
            raw_bytes = path.read_bytes()
        except OSError:
            self._checkpoint_cache.pop(role_id, None)
            return None
        if not raw_bytes:
            self._checkpoint_cache.pop(role_id, None)
            return None
        frames: list[dict[str, Any]] = []
        entries: list[dict[str, Any]] = []
        chain = ""
        count = 0
        record_seq = 0
        last_seq = 0
        valid_bytes = 0
        first_line_bytes = 0
        try:
            for raw_line in raw_bytes.splitlines(keepends=True):
                if not raw_line.endswith(b"\n"):
                    break
                valid_bytes += len(raw_line)
                if not first_line_bytes:
                    first_line_bytes = len(raw_line)
                raw = json.loads(
                    raw_line.decode("utf-8"),
                    parse_constant=reject_constant,
                )
                frame = self._validate_checkpoint_frame(
                    raw,
                    role_id=role_id,
                    previous_chain=chain,
                    previous_count=count,
                    previous_record_seq=record_seq,
                    previous_last_seq=last_seq,
                )
                entries.extend(frame["entries"])
                frames.append(frame)
                chain = str(frame["chain"])
                count = int(frame["count"])
                record_seq = int(frame["record_seq"])
                last_seq = int(frame["last_seq"])
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._checkpoint_cache.pop(role_id, None)
            return None
        if not frames or len(entries) != count:
            self._checkpoint_cache.pop(role_id, None)
            return None
        if record_seq > self._latest_seq():
            self._checkpoint_cache.pop(role_id, None)
            return None
        anchor = frames[-1]["anchor"]
        if record_seq > 0:
            current = self._record_anchor(record_seq)
            if not isinstance(anchor, dict) or current != anchor:
                self._checkpoint_cache.pop(role_id, None)
                return None
        elif anchor is not None:
            self._checkpoint_cache.pop(role_id, None)
            return None
        self._checkpoint_cache[role_id] = _CheckpointState(
            count=count,
            head_digest=self._raw_entry_digest(entries[0]) if entries else "",
            tail_digest=self._raw_entry_digest(entries[-1]) if entries else "",
            tail_seq=int(entries[-1]["seq"]) if entries else 0,
            chain=chain,
            base_bytes=first_line_bytes,
            file_size=valid_bytes,
            frames=len(frames),
        )
        return {
            "role_id": role_id,
            "last_seq": last_seq,
            "record_seq": record_seq,
            "anchor": copy.deepcopy(anchor),
            "card": copy.deepcopy(frames[-1]["card"]),
            "configs": copy.deepcopy(frames[-1]["configs"]),
            "history": entries,
        }

    def _validate_checkpoint_frame(
        self,
        raw: Any,
        *,
        role_id: str,
        previous_chain: str,
        previous_count: int,
        previous_record_seq: int,
        previous_last_seq: int,
    ) -> dict[str, Any]:
        """校验单帧检查点的形状、计数与链式摘要。"""
        if not isinstance(raw, dict):
            raise ValueError("检查点帧必须是对象")
        required = {
            "format",
            "role_id",
            "count",
            "last_seq",
            "record_seq",
            "anchor",
            "card",
            "configs",
            "entries",
            "chain",
        }
        if set(raw) != required:
            raise ValueError("检查点帧字段不匹配")
        if raw["format"] != "checkpoint-log-v1":
            raise ValueError("检查点格式不支持")
        if raw["role_id"] != role_id:
            raise ValueError("检查点角色不匹配")
        count = raw["count"]
        last_seq = raw["last_seq"]
        record_seq = raw["record_seq"]
        if (
            isinstance(count, bool)
            or not isinstance(count, int)
            or count < previous_count
            or isinstance(last_seq, bool)
            or not isinstance(last_seq, int)
            or last_seq < 0
            or last_seq < previous_last_seq
            or isinstance(record_seq, bool)
            or not isinstance(record_seq, int)
            or record_seq < last_seq
            or record_seq < previous_record_seq
        ):
            raise ValueError("检查点水位非法")
        anchor = raw["anchor"]
        if anchor is not None and not isinstance(anchor, dict):
            raise ValueError("检查点锚点非法")
        if not isinstance(raw["card"], dict) or not isinstance(
            raw["configs"], dict
        ):
            raise ValueError("检查点角色状态非法")
        entries = raw["entries"]
        if not isinstance(entries, list):
            raise ValueError("检查点历史非法")
        if count != previous_count + len(entries):
            raise ValueError("检查点历史计数不连续")
        for entry in entries:
            if (
                not isinstance(entry, dict)
                or isinstance(entry.get("seq"), bool)
                or not isinstance(entry.get("seq"), int)
                or entry["seq"] <= 0
            ):
                raise ValueError("检查点历史条目非法")
        expected = self._frame_chain(previous_chain, raw)
        if raw["chain"] != expected:
            raise ValueError("检查点链式摘要不匹配")
        return raw

    def _latest_seq(self) -> int:
        """返回记录流末端序号；存储未提供时全量读取一次。"""
        latest = getattr(self._records, "latest_seq", None)
        if isinstance(latest, int) and not isinstance(latest, bool):
            return latest
        records = self._records.read()
        return records[-1].seq if records else 0

    def _record_anchor(self, seq: int) -> dict[str, Any] | None:
        """返回指定序号记录的 kind 与内容指纹，用于识别记录流重写。"""
        if seq <= 0:
            return None
        found = self._records.read(after_seq=seq - 1, limit=1)
        if not found or found[0].seq != seq:
            return None
        record = found[0]
        payload = compact_json(
            {"kind": record.kind, "data": record.data},
            sort_keys=True,
            default=str,
        )
        return {
            "seq": record.seq,
            "kind": record.kind,
            "digest": hashlib.sha1(payload.encode("utf-8")).hexdigest(),
        }

    @staticmethod
    def _raw_entry_digest(entry: dict[str, Any]) -> str:
        """返回检查点原始历史条目的稳定摘要。"""
        payload = compact_json(entry, sort_keys=True, default=str)
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()

    def _checkpoint_path(self, role_id: str) -> Path:
        """返回角色检查点日志路径；文件名只使用稳定哈希。"""
        digest = hashlib.sha256(role_id.encode("utf-8")).hexdigest()[:16]
        directory = self._checkpoint_dir or Path(".")
        return directory / f"role-{digest}.ckpt.jsonl"

    def _checkpoint_due(self, replay: list[Record]) -> bool:
        """只有重放尾部达到间隔时才写新检查点，避免每次打开都落盘。"""
        return bool(replay) and len(replay) >= self._checkpoint_interval

    # -- 记录编码 --------------------------------------------------------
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
    def _checkpoint_entry(entry: HistoryEntry) -> dict:
        """生成检查点中的历史条目，保留已提交序号。"""
        return {**RoleStore._history_data(entry), "seq": entry.seq}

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
        """把已渲染历史条目转换成可记录的开放数据。"""
        return {
            "kind": entry.kind,
            "payload": copy.deepcopy(entry.payload),
            "source_id": entry.source_id,
            "turn_id": entry.turn_id,
            "recorded_at": entry.recorded_at,
            "meta": copy.deepcopy(entry.meta),
            "lane": entry.lane,
            "trust": entry.trust.value,
            "relation": entry.relation,
            "step": entry.step,
            "event_id": entry.event_id,
        }


# -- 重放投影 --------------------------------------------------------------


class _Projection:
    """重放过程中的可变角色状态。"""

    def __init__(self, card: RoleCard, configs: dict[str, Any]) -> None:
        """用打开时的兜底状态初始化投影。"""
        self.card = card
        self.configs = configs
        self.history: list[HistoryEntry] = []
        self.last_seq = 0

    def apply_checkpoint(self, data: dict[str, Any]) -> None:
        """用检查点重置卡片、配置与完整历史。"""
        self.card = RoleCard(**copy.deepcopy(data["card"]))
        self.configs = copy.deepcopy(data.get("configs") or {})
        self.history = [
            _decode_history_entry(raw) for raw in data.get("history") or []
        ]
        self.last_seq = int(data.get("last_seq", 0))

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
        """从 msg_append 记录中解码历史条目，并使用记录流序号。"""
        raw = copy.deepcopy(record.data["entry"])
        raw["seq"] = record.seq
        return _decode_history_entry(raw)


# -- 模块辅助 --------------------------------------------------------------


def _decode_history_entry(raw: dict) -> HistoryEntry:
    """从记录数据解码历史条目。"""
    return HistoryEntry(**copy.deepcopy(raw))


__all__ = ["RoleStore"]
