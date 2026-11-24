"""角色钩子层的默认记忆组件。

- memory_records：记忆/秘密记录模型；
- memory_store：记忆容器与 JSON 持久化；
- memory_sync：从角色历史与游戏视图增量同步；
- memory_retrieval：确定性检索与摘要；
- memory_contributor：上下文注入与角色状态渲染；
- memory_install：装配入口。
"""

from .memory_contributor import MemoryContributor, RoleStateContributor
from .memory_install import install
from .memory_records import MemoryRecord, SecretRecord
from .memory_retrieval import summarize_records
from .memory_store import MEMORY_STORE_VERSION, MemoryStore

__all__ = [
    "MEMORY_STORE_VERSION",
    "MemoryContributor",
    "MemoryRecord",
    "MemoryStore",
    "RoleStateContributor",
    "SecretRecord",
    "install",
    "summarize_records",
]
