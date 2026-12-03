"""记忆能力中心：持有权威 store，并装配检索注入来源。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .contributor import MemoryContributor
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
        include_dialogue: bool = False,
        view_provider: Callable[[str], dict[str, Any]] | None = None,
    ) -> MemoryContributor:
        """创建绑定当前 store 的上下文来源。"""
        return MemoryContributor(
            self._store,
            max_records=max_records,
            max_chars=max_chars,
            include_dialogue=include_dialogue,
            view_provider=view_provider,
        )


__all__ = ["MemoryService"]
