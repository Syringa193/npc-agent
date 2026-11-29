"""角色域公共入口：共享合同、角色管理器与更新注册表。

Role 只拥有卡、历史与写入不变量；可替换能力由 RoleServices 在组合根装配。
实现类从对应子模块显式导入，不作为角色域公共入口导出。
"""

from .manager import RoleManager
from .types import (
    ContextPolicy,
    GameView,
    HistoryEntry,
    Record,
    RecordStore,
    RoleCard,
    RolePatch,
    RoleUpdate,
    RoleUpdateRegistry,
    RoleView,
    ToolPolicy,
    default_role_update_registry,
)

__all__ = [
    "ContextPolicy",
    "GameView",
    "HistoryEntry",
    "Record",
    "RecordStore",
    "RoleCard",
    "RoleManager",
    "RolePatch",
    "RoleUpdate",
    "RoleUpdateRegistry",
    "RoleView",
    "ToolPolicy",
    "default_role_update_registry",
]
