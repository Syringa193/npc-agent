"""工具注册表：可注册的工具网关，插件与装配方共用。

ToolRegistry 既是插件注册点（api.register_tool），也是 agent 循环执行的
ToolGateway；每个注册项同时拥有 handler、描述与参数 schema。它不认识角色
与游戏，只按名字分发已注册的 handler。
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from conversation.types import ToolCall, ToolResult


@dataclass(frozen=True)
class ToolDefinition:
    """一个工具的处理器、说明与参数 schema。"""

    name: str
    handler: Callable
    description: str = ""
    schema: dict[str, Any] = field(default_factory=dict)


class ToolRegistry:
    """按名称分发的工具表，同时满足 ToolGateway 协议。"""

    def __init__(self) -> None:
        """创建空工具表。"""
        self._tools: dict[str, ToolDefinition] = {}

    def register(
        self,
        name: str,
        handler: Callable,
        *,
        description: str = "",
        schema: dict[str, Any] | None = None,
    ) -> Callable[[], None]:
        """注册工具定义，返回撤销函数。"""
        definition = ToolDefinition(
            name, handler, description, dict(schema or {})
        )
        previous = self._tools.get(name)
        self._tools[name] = definition

        def remove() -> None:
            """撤销本次注册并恢复旧工具定义。"""
            if self._tools.get(name) is definition:
                if previous is None:
                    self._tools.pop(name, None)
                else:
                    self._tools[name] = previous

        return remove

    async def execute(self, call: ToolCall, role_id: str) -> ToolResult:
        """按名称执行工具；未知工具返回失败结果。"""
        definition = self._tools.get(call.name)
        if definition is None:
            return ToolResult(call.call_id, False, error="unknown_tool")
        result = definition.handler(call, role_id)
        if inspect.isawaitable(result):
            result = await result
        return result

    def names(self) -> tuple[str, ...]:
        """返回排序后的工具名。"""
        return tuple(sorted(self._tools))

    def schemas(
        self, names: Iterable[str] | None = None
    ) -> list[dict[str, Any]]:
        """返回 OpenAI 兼容的工具 schema，可按白名单过滤。"""
        selected = set(names) if names is not None else set(self._tools)
        return [
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": self._tools[name].description,
                    "parameters": self._tools[name].schema
                    or {"type": "object", "properties": {}},
                },
            }
            for name in sorted(selected)
            if name in self._tools
        ]
