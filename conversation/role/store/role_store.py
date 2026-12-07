"""角色记录仓储：编码/解码、首次打开、状态重放与历史重建。

RoleStore 只处理角色记录的稳定形状：card 与 history 固定，configs 是开放的
可选配置袋。它返回 RoleState 或已提交历史，不持有活 Role，也不执行字段校验；
具体角色状态与原子事务仍由 Role/services 负责。

检查点是从记录流派生的侧车快照：包含某一时刻的完整 card/config/history，
只用于加快重放，随时可由记录流重建，不属于角色的权威记录。侧车缺失、损坏、
水位或锚点不符时整体回退到全量重放。
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from conversation.role.store.json_file import (
    atomic_write_json,
    read_json,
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
_REPLAY_KINDS = frozenset(
    {"role_opened", "role_snapshot", "msg_append", "msg_modify", "msg_delete"}
)


def _decode_history_entry(raw: dict) -> HistoryEntry:
    """解码历史条目；旧记录中的 message_role 被丢弃，由构造器推导 lane。"""
    data = copy.deepcopy(raw)
    data.pop("message_role", None)
    return HistoryEntry(**data)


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
        """达到间隔或 force 时写派生侧车快照；失败只记日志。"""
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
        """原子替换派生侧车快照；不写权威记录流。"""
        if self._checkpoint_dir is None:
            return False
        payload = self._checkpoint_payload(
            role_id,
            card=card,
            configs=configs,
            history=history,
            last_seq=last_seq,
        )
        atomic_write_json(self._checkpoint_path(role_id), payload)
        return True

    def flush_checkpoints(self) -> None:
        """等待已提交的异步侧车写落地；单 worker 保证后写不会先完成。"""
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

    def _schedule_checkpoint(
        self,
        role_id: str,
        *,
        card: RoleCard,
        configs: dict[str, Any],
        history: tuple[HistoryEntry, ...],
        last_seq: int,
    ) -> None:
        """在单线程池中异步写侧车；快照内容仍在调用线程构建。"""
        executor = self._checkpoint_executor
        if executor is None:
            return
        payload = self._checkpoint_payload(
            role_id,
            card=card,
            configs=configs,
            history=history,
            last_seq=last_seq,
        )
        future = executor.submit(
            atomic_write_json, self._checkpoint_path(role_id), payload
        )
        self._checkpoint_futures = [
            item for item in self._checkpoint_futures if not item.done()
        ]
        self._checkpoint_futures.append(future)

    def _checkpoint_payload(
        self,
        role_id: str,
        *,
        card: RoleCard,
        configs: dict[str, Any],
        history: tuple[HistoryEntry, ...],
        last_seq: int,
    ) -> dict[str, Any]:
        """构建与写入位置无关的侧车快照。"""
        record_seq = self._latest_seq()
        anchor = self._record_anchor(record_seq)
        if record_seq > 0 and anchor is None:
            raise ValueError("检查点锚点记录不存在")
        history_data = [
            self._checkpoint_entry(entry) for entry in history
        ]
        return {
            "role_id": role_id,
            "last_seq": int(last_seq),
            "record_seq": record_seq,
            "anchor": anchor,
            "card": asdict(card),
            "configs": copy.deepcopy(configs),
            "history": history_data,
            "history_digest": self._history_digest(history_data),
        }

    def records(self, role_id: str) -> list[Record]:
        """返回属于指定角色的权威记录；派生检查点是侧车文件，不在记录流。"""
        return [
            record
            for record in self._records.read()
            if self._belongs(record, role_id)
        ]

    def _read_checkpoint(self, role_id: str) -> dict[str, Any] | None:
        """读取并校验派生侧车快照；任何不一致都返回 None。"""
        if self._checkpoint_dir is None:
            return None
        try:
            data = read_json(self._checkpoint_path(role_id))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("role_id") != role_id:
            return None
        last_seq = data.get("last_seq")
        record_seq = data.get("record_seq")
        if (
            isinstance(last_seq, bool)
            or not isinstance(last_seq, int)
            or last_seq < 0
            or isinstance(record_seq, bool)
            or not isinstance(record_seq, int)
            or record_seq < last_seq
        ):
            return None
        if record_seq > self._latest_seq():
            return None
        anchor = data.get("anchor")
        if record_seq > 0:
            current = self._record_anchor(record_seq)
            if not isinstance(anchor, dict) or current != anchor:
                return None
        elif anchor is not None:
            return None
        history = data.get("history")
        if not isinstance(history, list) or any(
            not isinstance(raw, dict) for raw in history
        ):
            return None
        if data.get("history_digest") != self._history_digest(history):
            return None
        if not isinstance(data.get("card"), dict):
            return None
        if not isinstance(data.get("configs"), dict):
            return None
        return data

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
        payload = json.dumps(
            {"kind": record.kind, "data": record.data},
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        return {
            "seq": record.seq,
            "kind": record.kind,
            "digest": hashlib.sha1(payload.encode("utf-8")).hexdigest(),
        }

    @staticmethod
    def _history_digest(history: list[dict[str, Any]]) -> str:
        """返回检查点历史的稳定摘要。"""
        payload = json.dumps(
            history,
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()

    def _checkpoint_path(self, role_id: str) -> Path:
        """返回角色侧车快照文件路径；文件名只使用稳定哈希。"""
        digest = hashlib.sha256(role_id.encode("utf-8")).hexdigest()[:16]
        directory = self._checkpoint_dir or Path(".")
        return directory / f"role-{digest}.ckpt.json"

    def _checkpoint_due(self, replay: list[Record]) -> bool:
        """只有重放尾部达到间隔时才写新检查点，避免每次打开都落盘。"""
        return bool(replay) and len(replay) >= self._checkpoint_interval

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
            "source_kind": entry.source_kind,
            "trust": entry.trust.value,
            "relation": entry.relation,
            "identified": entry.identified,
            "modality": entry.modality,
            "step": entry.step,
            "event_id": entry.event_id,
            "renderer": entry.renderer,
            "render_version": entry.render_version,
        }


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
        return _decode_history_entry(raw)

    def _replace(self, entry: HistoryEntry) -> None:
        """按序号替换历史条目；不存在时追加。"""
        for index, current in enumerate(self.history):
            if current.seq == entry.seq:
                self.history[index] = entry
                return
        self.history.append(entry)


__all__ = ["RoleStore"]
