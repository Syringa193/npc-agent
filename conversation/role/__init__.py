"""角色域公共入口：共享合同、字段级 RoleUpdate、管理器与类型。

Role 直接持有 card、history、开放 configs 与运行依赖。实现类从对应子模块
显式导入，不作为角色域公共入口导出。
"""

from .manager import RoleManager
from .protocols import RoleStoreProtocol, StoreProtocol
from .types import (
    ContextPolicy,
    HistoryEntry,
    ProviderCapabilities,
    Record,
    RoleCard,
    RolePatch,
    RoleState,
    RoleUpdate,
    RoleUpdateError,
    RoleView,
    RoleViewOptions,
    RoleWritePolicy,
    RoleWriter,
    ToolPolicy,
    TrustLevel,
)

__all__ = [
    "ContextPolicy",
    "HistoryEntry",
    "ProviderCapabilities",
    "Record",
    "RoleCard",
    "RoleManager",
    "RolePatch",
    "RoleState",
    "RoleStoreProtocol",
    "RoleUpdate",
    "RoleUpdateError",
    "RoleView",
    "RoleViewOptions",
    "RoleWritePolicy",
    "RoleWriter",
    "StoreProtocol",
    "ToolPolicy",
    "TrustLevel",
]
