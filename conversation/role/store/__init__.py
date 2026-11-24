"""角色持久化：存档协议、本地 JSON 实现与通用文件工具。"""

from .contracts import (
    ROLE_RECORD_VERSION,
    RoleRecord,
    RoleStore,
)
from .json_file import StoreKeyError, atomic_write_json, read_json, safe_key
from .json_store import JsonRoleStore

__all__ = [
    "ROLE_RECORD_VERSION",
    "JsonRoleStore",
    "RoleRecord",
    "RoleStore",
    "StoreKeyError",
    "atomic_write_json",
    "read_json",
    "safe_key",
]
