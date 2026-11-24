"""默认记忆插件的装配入口。"""

from __future__ import annotations

from conversation.role.hooks.api import RoleHookAPI

from .memory_contributor import MemoryContributor, RoleStateContributor
from .memory_store import MemoryStore


def install(
    api: RoleHookAPI,
    store: MemoryStore | None = None,
    *,
    max_records: int = 6,
    max_memory_chars: int = 1200,
    max_state_chars: int = 800,
    include_dialogue: bool = False,
) -> MemoryStore:
    """把记忆与角色状态 contributor 注册到 role hooks；返回 store 供存档/测试。"""
    store = store or MemoryStore()
    api.register_contributor(
        MemoryContributor(
            store,
            max_records=max_records,
            max_chars=max_memory_chars,
            include_dialogue=include_dialogue,
        )
    )
    api.register_contributor(RoleStateContributor(max_chars=max_state_chars))
    return store


__all__ = ["install"]
