"""记忆能力的装配入口：注册 contributor，默认路径返回权威 MemoryService。

自定义上下文来源直接作为 contributor 注入，不为记忆再定义一层策略协议。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from conversation.role.protocols import ContextContributor

from .index import LorebookIndex
from .service import MemoryService
from .store import MemoryStore


def install(
    register: Callable[[ContextContributor], Callable[[], None]],
    store: MemoryStore | None = None,
    *,
    contributor: ContextContributor | None = None,
    max_records: int = 6,
    max_memory_chars: int = 1200,
    max_tokens: int | None = None,
    include_dialogue: bool = False,
    view_provider: Callable[[str], dict[str, Any]] | None = None,
    index: LorebookIndex | None = None,
) -> MemoryService | None:
    """注册记忆 contributor；自定义来源直接注入，默认路径返回服务。"""
    if contributor is not None:
        register(contributor)
        return None
    service = MemoryService(store)
    register(
        service.contributor(
            max_records=max_records,
            max_chars=max_memory_chars,
            max_tokens=max_tokens,
            include_dialogue=include_dialogue,
            view_provider=view_provider,
            index=index,
        )
    )
    return service


__all__ = ["install"]
