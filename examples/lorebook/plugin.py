"""Lorebook 外部插件：在宿主/会话装配期注册 contributor、recall 工具与事件。

它不进入核心，也不依赖 loader 的 role 钩子；宿主通过 `install_lorebook(pipeline)`
显式注入上下文来源。角色 configs.tool.allowed 需包含 `recall` 才会把工具发给模型。
关闭时撤销 contributor、工具、事件订阅与 BM25 分片。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

from conversation.role.protocols import ContextContributor
from conversation.role.types import TurnStarted

from .index import LorebookIndex
from .service import MemoryService
from .store import MemoryStore
from .tool import RecallTool


class LorebookHost(Protocol):
    """Lorebook 装配所需的最小宿主面；Pipeline 与 GameSession 都满足。"""

    def make_api(self) -> Any:
        """创建插件注册 API。"""
        ...

    def register_context_source(
        self, contributor: ContextContributor
    ) -> Callable[[], None]:
        """注册长期上下文来源并返回撤销函数。"""
        ...


class LorebookPlugin:
    """把记忆存储、BM25 索引、上下文注入与 recall 工具收在一个可关闭门面下。"""

    def __init__(
        self,
        host: LorebookHost,
        *,
        store: MemoryStore | None = None,
        view_provider: Callable[[str], dict[str, Any]] | None = None,
        max_records: int = 6,
        max_chars: int = 1200,
        max_tokens: int | None = None,
        include_dialogue: bool = False,
        recall_results: int = 4,
        recall_chars: int = 1200,
        recall_calls_per_turn: int = 2,
        recall_cooldown_turns: int = 0,
    ) -> None:
        """保存宿主门面、记忆存储、视图来源与召回预算。"""
        self._host = host
        self._store = store or MemoryStore()
        self._service = MemoryService(self._store)
        self._index = LorebookIndex(self._store)
        self._view_provider = view_provider
        self._max_records = max_records
        self._max_chars = max_chars
        self._max_tokens = max_tokens
        self._include_dialogue = include_dialogue
        self._api = host.make_api()
        self._recall = RecallTool(
            self._index,
            view_provider=view_provider,
            max_results=recall_results,
            max_chars=recall_chars,
            max_calls_per_turn=recall_calls_per_turn,
            cooldown_turns=recall_cooldown_turns,
        )
        self._unregister: Callable[[], None] | None = None
        self._installed = False

    @property
    def store(self) -> MemoryStore:
        """返回插件的记忆存储，供宿主存档/测试读取。"""
        return self._store

    @property
    def installed(self) -> bool:
        """返回插件是否已注册且未关闭。"""
        return self._installed

    def install(self) -> "LorebookPlugin":
        """注册上下文来源、recall 工具与回合事件；可重复调用。"""
        if self._installed:
            return self
        try:
            self._unregister = self._host.register_context_source(
                self._service.contributor(
                    max_records=self._max_records,
                    max_chars=self._max_chars,
                    max_tokens=self._max_tokens,
                    include_dialogue=self._include_dialogue,
                    view_provider=self._view_provider,
                    index=self._index,
                )
            )
            self._recall.install(self._api)
            self._api.on_event(TurnStarted, self._recall.on_turn_started)
        except Exception:
            self.close()
            raise
        self._installed = True
        return self

    def close(self) -> None:
        """撤销上下文来源、工具、事件订阅与 BM25 索引分片。"""
        if self._unregister is not None:
            self._unregister()
            self._unregister = None
        self._api.close()
        self._index.clear()
        self._installed = False


def install_lorebook(
    host: LorebookHost,
    *,
    store: MemoryStore | None = None,
    view_provider: Callable[[str], dict[str, Any]] | None = None,
    **options: Any,
) -> LorebookPlugin:
    """创建一个 Lorebook 插件并立即装配；返回可关闭实例。"""
    return LorebookPlugin(
        host,
        store=store,
        view_provider=view_provider,
        **options,
    ).install()


__all__ = ["LorebookHost", "LorebookPlugin", "install_lorebook"]
