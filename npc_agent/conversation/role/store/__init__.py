"""角色持久化：存档协议与本地 JSON 实现（role 域内部设施）。"""

from .contracts import (
    ROLE_RECORD_VERSION,
    RoleRecord,
    RoleStore,
)
from .json_store import JsonRoleStore

__all__ = [
    "ROLE_RECORD_VERSION",
    "JsonRoleStore",
    "RoleRecord",
    "RoleStore",
]
