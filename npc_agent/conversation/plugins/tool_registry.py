"""工具注册表：可注册的工具网关，插件与装配方共用。

ToolRegistry 既是插件注册点（api.register_tool），也是 agent 循环执行的
ToolGateway；它不认识角色与游戏，只按名字分发给已注册的 handler。
"""

from __future__ import annotations

import inspect
from collections.abc import Callable

from npc_agent.shared.tool_contracts import ToolCall, ToolResult


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Callable] = {}

    def register(self, name: str, handler: Callable) -> Callable[[], None]:
        previous = self._tools.get(name)
        self._tools[name] = handler

        def remove() -> None:
            if self._tools.get(name) is handler:
                if previous is None:
                    self._tools.pop(name, None)
                else:
                    self._tools[name] = previous

        return remove

    async def execute(self, call: ToolCall, role_id: str) -> ToolResult:
        handler = self._tools.get(call.name)
        if handler is None:
            return ToolResult(call.call_id, False, error="unknown_tool")
        result = handler(call, role_id)
        if inspect.isawaitable(result):
            result = await result
        return result
