"""记忆能力的装配入口：注册 contributor 并返回权威 MemoryStrategy。

默认路径创建 MemoryService；传入自定义策略时只注册它的 contributor 并原样返回，
下方默认记录数、字符预算等参数不再解释。
"""

from __future__ import annotations

from conversation.role.hooks.api import RoleHookAPI
from conversation.role.protocols import MemoryStrategy

from .service import MemoryService
from .store import MemoryStore


def install(
    api: RoleHookAPI,
    store: MemoryStore | None = None,
    *,
    strategy: MemoryStrategy | None = None,
    max_records: int = 6,
    max_memory_chars: int = 1200,
    include_dialogue: bool = False,
) -> MemoryStrategy:
    """注册记忆 contributor；自定义策略自行解释下方默认实现参数。"""
    if strategy is not None:
        api.register_contributor(strategy.contributor())
        return strategy
    service = MemoryService(store)
    api.register_contributor(
        service.contributor(
            max_records=max_records,
            max_chars=max_memory_chars,
            include_dialogue=include_dialogue,
        )
    )
    return service


__all__ = ["install"]
