"""角色内部钩子 API（第三层）：只给角色域插件使用。

与表层 PluginAPI 分开：这里看不到节点/边/调度，也不会被普通扩展拿到。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from npc_agent.conversation.role.hooks.role_hooks import RoleHooks

if TYPE_CHECKING:
    from npc_agent.conversation.role.context.builder import ContextBuilder


class RoleHookAPI:
    def __init__(
        self, hooks: RoleHooks, builder: "ContextBuilder | None" = None
    ) -> None:
        self._hooks = hooks
        self._builder = builder
        self._subscriptions: list[Callable[[], None]] = []

    def _track(self, unsub: Callable[[], None]) -> Callable[[], None]:
        self._subscriptions.append(unsub)
        return unsub

    def register_contributor(self, contributor: Any) -> Callable[[], None]:
        """注册一个上下文来源；与钩子一起在 close() 时撤销。"""
        if self._builder is None:
            return lambda: None
        return self._track(self._builder.register(contributor))

    def on_after_context_build(self, fn: Callable) -> Callable[[], None]:
        return self._track(self._hooks.on_after_context_build(fn))

    def on_before_llm_request(self, fn: Callable) -> Callable[[], None]:
        return self._track(self._hooks.on_before_llm_request(fn))

    def on_before_parse(self, fn: Callable) -> Callable[[], None]:
        return self._track(self._hooks.on_before_parse(fn))

    def on_after_parse(self, fn: Callable) -> Callable[[], None]:
        return self._track(self._hooks.on_after_parse(fn))

    def on_before_tool_call(self, fn: Callable) -> Callable[[], None]:
        return self._track(self._hooks.on_before_tool_call(fn))

    def on_after_tool_call(self, fn: Callable) -> Callable[[], None]:
        return self._track(self._hooks.on_after_tool_call(fn))

    def close(self) -> None:
        for unsub in reversed(self._subscriptions):
            unsub()
        self._subscriptions.clear()
