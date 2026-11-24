"""本地 JSON 存档实现：每个角色一个文件，写入原子化。

形如 {"version", "saved_at", "history"}；接真实游戏时
换成存档系统实现，其余层无感。写入走通用原子 JSON 工具，路径由安全键
生成；版本迁移入口留在 `_migrate`，格式升级时在这里逐级转换。
"""

import time
from pathlib import Path

from conversation.role.store.contracts import (
    ROLE_RECORD_VERSION,
    RoleRecord,
)
from conversation.role.store.json_file import (
    StoreKeyError,
    atomic_write_json,
    read_json,
    safe_key,
)
from conversation.types import HistoryEntry


class JsonRoleStore:
    """每个角色一个 JSON 文件的本地存档实现。"""

    def __init__(self, directory: Path) -> None:
        """创建存档目录。"""
        self._dir = Path(directory)
        self._dir.mkdir(parents=True, exist_ok=True)

    def _path(self, role_id: str) -> Path:
        """把角色 id 映射成安全文件名。"""
        return self._dir / f"{safe_key(role_id)}.json"

    def _migrate(self, data: dict, version: int) -> dict:
        """旧格式升级入口；当前所有历史版本共享 history 结构。"""
        if version > ROLE_RECORD_VERSION:
            raise ValueError(
                f"存档版本 {version} 高于当前支持版本 {ROLE_RECORD_VERSION}"
            )
        return data

    def load(self, role_id: str) -> RoleRecord:
        """读取角色历史；文件缺失时返回空记录。"""
        path = self._path(role_id)
        data = read_json(path)
        if data is None:
            return RoleRecord()
        if not isinstance(data, dict):
            raise ValueError(f"角色存档格式错误: {path}")
        version = int(data.get("version", 0))
        data = self._migrate(data, version)
        return RoleRecord(
            history=[
                HistoryEntry(
                    item["kind"],
                    dict(item.get("payload") or {}),
                    source_id=item.get("source_id"),
                    meta=dict(item.get("meta") or {}),
                )
                for item in data.get("history", [])
            ],
            version=version or ROLE_RECORD_VERSION,
            saved_at=data.get("saved_at"),
        )

    def save(self, role_id: str, history: list[HistoryEntry]) -> None:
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
