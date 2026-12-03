"""测试专用记忆示例：记录、同步、检索与上下文注入。

这不是框架能力，只服务于 tests 下的灰港场景；框架层不再保留 memory 目录，
后续如需正式实现应重新设计。
"""

from .contributor import MemoryContributor
from .install import install
from .records import MemoryRecord, SecretRecord
from .retrieval import summarize_records
from .service import MemoryService
from .store import MemoryStore

__all__ = [
    "MemoryContributor",
    "MemoryRecord",
    "MemoryService",
    "MemoryStore",
    "SecretRecord",
    "install",
    "summarize_records",
]
