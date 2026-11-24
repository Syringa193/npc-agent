"""角色钩子层的默认组件（非核心）。"""

from .memory import (
    MemoryContributor,
    MemoryRecord,
    MemoryStore,
    RoleStateContributor,
    SecretRecord,
    install,
    summarize_records,
)

__all__ = [
    "MemoryContributor",
    "MemoryRecord",
    "MemoryStore",
    "RoleStateContributor",
    "SecretRecord",
    "install",
    "summarize_records",
]
