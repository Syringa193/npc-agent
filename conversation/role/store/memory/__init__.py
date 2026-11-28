"""角色记忆能力包：记录、存储、同步、检索与上下文注入。

records 定义记忆与秘密；store 负责去重和持久化；sync 从历史与游戏视图增量
同步；retrieval 提供确定性检索与摘要；contributor 只负责渲染进门控后的结果。
"""

from .contributor import MemoryContributor
from .install import install
from .records import MemoryRecord, SecretRecord
from .retrieval import summarize_records
from .service import MemoryService
from .store import MEMORY_STORE_VERSION, MemoryStore

__all__ = [
    "MEMORY_STORE_VERSION",
    "MemoryContributor",
    "MemoryRecord",
    "MemoryService",
    "MemoryStore",
    "SecretRecord",
    "install",
    "summarize_records",
]
