"""记忆能力中心：持有权威 store，并装配检索注入来源。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .contributor import MemoryContributor
from .index import LorebookIndex
from .store import MemoryStore


class MemoryService:
    """把记忆存储与来源装配收在一个窄门面下。"""

    def __init__(self, store: MemoryStore | None = None) -> None:
        """持有或创建记忆存储。"""
        self._store = store or MemoryStore()

    @property
    def store(self) -> MemoryStore:
        """返回当前权威记忆存储；引用不可重新赋值。"""
        return self._store

    def contributor(
        self,
        *,
        max_records: int = 6,
        max_chars: int = 1200,
        max_tokens: int | None = None,
        include_dialogue: bool = False,
        view_provider: Callable[[str], dict[str, Any]] | None = None,
        index: LorebookIndex | None = None,
    ) -> MemoryContributor:
        """创建绑定当前 store 与可选 BM25 索引的上下文来源。"""
        return MemoryContributor(
            self._store,
            max_records=max_records,
            max_chars=max_chars,
            max_tokens=max_tokens,
            include_dialogue=include_dialogue,
            view_provider=view_provider,
            index=index,
        )


__all__ = ["MemoryService"]
