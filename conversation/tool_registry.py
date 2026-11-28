"""工具注册表：可注册的工具网关，插件与装配方共用。

ToolRegistry 既是插件注册点（api.register_tool），也是 agent 循环执行的
只读 ToolGateway；每个注册项同时拥有 handler、描述与参数 schema。它不认识
角色或游戏，只按名字分发已注册 handler，执行前按 schema 拒绝非法参数；
改变游戏状态的操作应注册为 action。参数校验是本注册表的私有 helper，随表
内置；工具输出限额等角色侧钩子能力在 role/agent/tool_limits.py。
"""

from __future__ import annotations

import inspect
import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from conversation.role.types import ToolCall, ToolResult


@dataclass(frozen=True)
class ToolDefinition:
    """一个只读工具的处理器、说明与参数 schema。"""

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

    async def execute(self, call: ToolCall, role_id: str) -> ToolResult | None:
        """按名称执行只读工具；无观察载荷时允许返回 None。"""
        definition = self._tools.get(call.name)
        if definition is None:
            return ToolResult(call.call_id, False, error="unknown_tool")
        try:
            validate_arguments(definition.schema, call.arguments)
        except ToolArgumentError as exc:
            return ToolResult(call.call_id, False, error=f"invalid_arguments: {exc}")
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


class ToolArgumentError(ValueError):
    """工具参数不符合已注册 schema。"""


def validate_arguments(schema: dict[str, Any], arguments: dict[str, Any]) -> None:
    """按注册 schema 校验参数，并统一抛出 ToolArgumentError。"""
    _validate(schema, arguments, "arguments")


def _validate(schema: dict[str, Any], value: Any, path: str) -> None:
    """按当前支持的 schema 子集递归校验单个值。"""
    expected = schema.get("type")
    if expected is not None and not _matches_type(value, expected):
        raise ToolArgumentError(f"{path} 必须是 {expected}")
    if "const" in schema and value != schema["const"]:
        raise ToolArgumentError(f"{path} 必须等于 {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        raise ToolArgumentError(f"{path} 不在允许值中")

    if isinstance(value, dict):
        properties = schema.get("properties") or {}
        required = schema.get("required") or ()
        for name in required:
            if name not in value:
                raise ToolArgumentError(f"{path} 缺少字段 {name}")
        additional = schema.get("additionalProperties", True)
        for name, item in value.items():
            if name in properties:
                _validate(properties[name], item, f"{path}.{name}")
            elif additional is False:
                raise ToolArgumentError(f"{path} 包含未知字段 {name}")
            elif isinstance(additional, dict):
                _validate(additional, item, f"{path}.{name}")
    elif isinstance(value, list):
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                _validate(item_schema, item, f"{path}[{index}]")
    elif isinstance(value, str):
        minimum = schema.get("minLength")
        maximum = schema.get("maxLength")
        if minimum is not None and len(value) < minimum:
            raise ToolArgumentError(f"{path} 长度不能小于 {minimum}")
        if maximum is not None and len(value) > maximum:
            raise ToolArgumentError(f"{path} 长度不能大于 {maximum}")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            raise ToolArgumentError(f"{path} 必须是有限数字")
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if minimum is not None and value < minimum:
            raise ToolArgumentError(f"{path} 不能小于 {minimum}")
        if maximum is not None and value > maximum:
            raise ToolArgumentError(f"{path} 不能大于 {maximum}")


def _matches_type(value: Any, expected: str) -> bool:
    """判断单个值是否匹配 JSON Schema 基础类型。"""
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    return False