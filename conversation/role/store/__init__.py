"""角色存档文件工具入口，只导出路径安全、JSON 读取与原子写入。

JsonRoleStore 从 json_store 子模块显式导入，避免文件工具 import 时连带初始化
具体存档实现；store 只拥有历史，不保存角色卡或运行态。
"""

from .json_file import StoreKeyError, atomic_write_json, read_json, safe_key

__all__ = [
    "StoreKeyError",
    "atomic_write_json",
    "read_json",
    "safe_key",
]
