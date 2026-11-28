"""本地 JSON 角色存档：每角色一个文件，原子写入并校验版本。

记录形如 version/saved_at/history，路径由安全键生成。当前设计只接受当前
版本，不提供旧 Message 格式兼容迁移；自定义游戏存档可实现同一 RoleStore 合同。
"""

import time
from collections.abc import Sequence
from pathlib import Path

from conversation.role.store.json_file import (
    StoreKeyError,
    atomic_write_json,
    read_json,
    safe_key,
)
from conversation.role.types import ROLE_RECORD_VERSION, HistoryEntry, RoleRecord


class JsonRoleStore:
    """每个角色一个 JSON 文件的本地存档实现。"""

    def __init__(self, directory: Path) -> None:
        """创建存档目录。"""
        self._dir = Path(directory)
        self._dir.mkdir(parents=True, exist_ok=True)

    def _path(self, role_id: str) -> Path:
        """把角色 id 映射成安全文件名。"""
        return self._dir / f"{safe_key(role_id)}.json"

    def _validate_version(self, version: int) -> None:
        """校验存档版本；当前设计不提供旧格式兼容迁移。"""
        if version != ROLE_RECORD_VERSION:
            raise ValueError(
                f"不支持角色存档版本 {version}，当前版本为 {ROLE_RECORD_VERSION}"
            )

    @staticmethod
    def _parse_history(path: Path, value: object) -> list[HistoryEntry]:
        """解析并校验带严格递增 seq 的历史列表。

        kind 必须非空，payload/meta 必须为对象，source_id 只能是字符串或 None；
        bool 不算合法 seq。当前版本不迁移旧格式，任何损坏都拒绝整份存档。
        """
        if not isinstance(value, list):
            raise ValueError(f"角色存档 history 必须是数组: {path}")
        history: list[HistoryEntry] = []
        previous_seq = 0
        for index, item in enumerate(value):
            if not isinstance(item, dict):
                raise ValueError(f"角色存档历史项必须是对象: {path}#{index}")
            kind = item.get("kind")
            if not isinstance(kind, str) or not kind:
                raise ValueError(f"角色存档历史项缺少 kind: {path}#{index}")
            payload = item.get("payload", {})
            meta = item.get("meta", {})
            if not isinstance(payload, dict) or not isinstance(meta, dict):
                raise ValueError(f"角色存档 payload/meta 必须是对象: {path}#{index}")
            source_id = item.get("source_id")
            if source_id is not None and not isinstance(source_id, str):
                raise ValueError(f"角色存档 source_id 必须是字符串: {path}#{index}")
            seq = item.get("seq")
            if isinstance(seq, bool) or not isinstance(seq, int) or seq <= previous_seq:
                raise ValueError(f"角色存档 seq 必须严格递增: {path}#{index}")
            history.append(
                HistoryEntry(
                    kind,
                    dict(payload),
                    source_id=source_id,
                    meta=dict(meta),
                    seq=seq,
                )
            )
            previous_seq = seq
        return history

    def load(self, role_id: str) -> RoleRecord:
        """读取角色历史；文件缺失时返回空记录。"""
        path = self._path(role_id)
        data = read_json(path)
        if data is None:
            return RoleRecord()
        if not isinstance(data, dict):
            raise ValueError(f"角色存档格式错误: {path}")
        version = int(data.get("version", 0))
        self._validate_version(version)
        saved_at = data.get("saved_at")
        if saved_at is not None and not isinstance(saved_at, (int, float)):
            raise ValueError(f"角色存档 saved_at 必须是数字: {path}")
        return RoleRecord(
            history=self._parse_history(path, data.get("history", [])),
            version=version,
            saved_at=saved_at,
        )

    def save(self, role_id: str, history: Sequence[HistoryEntry]) -> None:
        """原子写入角色历史与版本信息。"""
        atomic_write_json(
            self._path(role_id),
            {
                "version": ROLE_RECORD_VERSION,
                "saved_at": time.time(),
                "history": [
                    {
                        "kind": entry.kind,
                        "payload": entry.payload,
                        "source_id": entry.source_id,
                        "meta": entry.meta,
                        "seq": entry.seq,
                    }
                    for entry in history
                ],
            },
        )

    def delete(self, role_id: str) -> bool:
        """删除角色存档；返回是否存在并已删除。"""
        path = self._path(role_id)
        if not path.exists():
            return False
        path.unlink()
        return True

    def list_ids(self) -> tuple[str, ...]:
        """列出目录中可安全映射为角色 id 的文件。"""
        ids: list[str] = []
        for path in self._dir.glob("*.json"):
            try:
                ids.append(safe_key(path.stem))
            except StoreKeyError:
                continue
        return tuple(sorted(ids))
