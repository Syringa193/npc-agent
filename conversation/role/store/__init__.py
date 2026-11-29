"""角色记录存储入口：基础合同在 role/types，具体实现按子模块显式导入。"""

from .json_file import StoreKeyError, atomic_write_json, read_json, safe_key
from .record_store import JsonRecordStore, MemoryRecordStore

__all__ = [
    "JsonRecordStore",
    "MemoryRecordStore",
    "StoreKeyError",
    "atomic_write_json",
    "read_json",
    "safe_key",
]
