"""角色存档协议与纯数据记录：游戏侧实现 RoleStore 即可恢复历史。

store 只认纯数据：中立历史条目。长期记忆、运行时激活状态等由开发者自行处理，
核心存档不内置。
"""

from dataclasses import dataclass, field
from typing import Protocol

from conversation.types import HistoryEntry

ROLE_RECORD_VERSION = 6


@dataclass
class RoleRecord:
    """角色存档的纯数据记录。"""

    history: list[HistoryEntry] = field(default_factory=list)
    version: int = ROLE_RECORD_VERSION
    saved_at: float | None = None


class RoleStore(Protocol):
    """存档侧协议：游戏把自己的 save/load 实现成这个接口即可恢复历史。

    本地实现要求 role_id 可作为单级文件名；自定义实现可自行决定映射方式。
    """

    def load(self, role_id: str) -> RoleRecord:
        """读取角色历史；不存在时返回空记录。"""
        ...

    def save(self, role_id: str, history: list[HistoryEntry]) -> None:
        """覆盖保存角色历史。"""
        ...

    def delete(self, role_id: str) -> bool:
        """删除存档；返回是否存在并已删除。"""
        ...

    def list_ids(self) -> tuple[str, ...]:
        """列出所有可读取的角色 id。"""
        ...
