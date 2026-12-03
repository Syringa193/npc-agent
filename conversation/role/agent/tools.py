"""Agent 工具逻辑：注册表、消息回填、输出预算与工具结果限制。

ToolRegistry 由插件/装配方注册，agent 是工具的唯一执行消费者。本模块拥有
工具注册、schema 校验、消息回填与输出限额，不产生游戏状态副作用。
"""

from __future__ import annotations

import copy
import inspect
import json
import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from conversation.role.hooks.api import RoleHookAPI
from conversation.role.protocols import ToolGateway
from conversation.role.types import (
    Message,
    ModelResponse,
    RoleHookContext,
    ToolCall,
    ToolExchange,
    ToolResult,
    to_jsonable,
)


@dataclass(frozen=True)
class ToolDefinition:
    """一个只读工具的处理器、说明与参数 schema。"""

    name: str
    handler: Callable
    description: str = ""
    schema: dict[str, Any] = field(default_factory=dict)


class ToolArgumentError(ValueError):
    """工具参数不符合已注册 schema。"""


class ToolRegistry(ToolGateway):
    """按名称分发的工具表，同时满足 ToolGateway 接口。"""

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
            name, handler, description, copy.deepcopy(schema or {})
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
                    "parameters": copy.deepcopy(self._tools[name].schema)
                    or {"type": "object", "properties": {}},
                },
            }
            for name in sorted(selected)
            if name in self._tools
        ]


def validate_arguments(schema: dict[str, Any], arguments: dict[str, Any]) -> None:
    """按注册 schema 的受支持子集校验参数，并抛出 ToolArgumentError。

    当前支持 type/const/enum/properties/required/additionalProperties/items/
    minLength/maxLength/minimum/maximum；其他 JSON Schema 关键字不参与校验。
    """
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


def text_tool_envelope(response: ModelResponse) -> str:
    """按变换后的响应重建文本工具信封，保证声明与实际执行一致。"""
    payload = {
        **response.data,
        "say": response.say,
        "actions": response.actions,
        "effects": response.effects,
        "role_updates": [
            {"field": update.field, "value": to_jsonable(update.value)}
            for update in response.role_updates
        ],
        "tools": [
            {
                "call_id": call.call_id,
                "name": call.name,
                "arguments": call.arguments,
            }
            for call in response.tool_calls
        ],
    }
    return json.dumps(to_jsonable(payload), ensure_ascii=False)


def assistant_tool_message(
    raw: str, tool_calls: tuple[ToolCall, ...]
) -> Message:
    """包装 assistant 文本，并在原生工具协议下保留调用声明。"""
    return Message("assistant", raw, tool_calls=tool_calls)


def tool_result_message(
    call: ToolCall, content: object, *, native: bool
) -> Message:
    """把只读工具结果序列化为原生 tool 消息或文本工具结果消息。"""
    try:
        body = json.dumps(content, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        body = str(content)
    if native:
        return Message("tool", body, tool_call_id=call.call_id)
    return Message("system", f"[工具结果 {call.name}]\n{body}")


def truncate_tool_text(
    text: str,
    *,
    max_bytes: int = 8192,
    max_lines: int = 200,
    retain: str = "tail",
) -> tuple[str, bool]:
    """按 UTF-8 字节与行数双预算裁剪文本，并返回是否截断。

    截断标记本身也占预算；head 适合结构化开头，tail 适合日志。单行超限时按
    UTF-8 边界截取，未超限则原样返回文本。
    """
    if retain not in {"head", "tail"}:
        raise ValueError("retain 必须是 head 或 tail")
    max_bytes = max(1, max_bytes)
    max_lines = max(1, max_lines)
    raw = text.encode("utf-8")
    lines = text.splitlines(keepends=True)
    if len(raw) <= max_bytes and len(lines) <= max_lines:
        return text, False

    label = "头部" if retain == "head" else "尾部"
    marker = f"...[截断：原 {len(raw)} 字节/{len(lines)} 行，保留{label}]"
    marker = _utf8_edge(marker, max_bytes, "head")
    marker_bytes = len(marker.encode("utf-8"))
    content_budget = max(0, max_bytes - marker_bytes - 1)
    line_budget = max(0, max_lines - 1)

    selected: list[str] = []
    used = 0
    candidates = lines if retain == "head" else list(reversed(lines))
    for line in candidates:
        size = len(line.encode("utf-8"))
        if len(selected) >= line_budget or used + size > content_budget:
            break
        selected.append(line)
        used += size
    if not selected and lines and line_budget and content_budget:
        partial = _utf8_edge(
            lines[0] if retain == "head" else lines[-1],
            content_budget,
            retain,
        )
        selected.append(partial)
    if retain == "tail":
        selected.reverse()
    separator = "\n" if selected else ""
    return "".join(selected) + separator + marker, True


def _utf8_edge(text: str, max_bytes: int, retain: str) -> str:
    """在单行超限时按 UTF-8 边界截取头部或尾部。"""
    raw = text.encode("utf-8")
    edge = raw[:max_bytes] if retain == "head" else raw[-max_bytes:]
    return edge.decode("utf-8", errors="ignore")


def install_tool_limits(
    api: RoleHookAPI,
    *,
    max_bytes: int = 8192,
    max_lines: int = 200,
    retain: str = "tail",
) -> Callable[[], None]:
    """注册默认工具输出裁剪钩子，并返回撤销函数。"""
    if retain not in {"head", "tail"}:
        raise ValueError("retain 必须是 head 或 tail")

    def limit(context: RoleHookContext, exchange: ToolExchange) -> ToolExchange:
        """使用本次安装参数裁剪一个工具结果。"""
        result = exchange.result
        if not result.ok or result.content is None:
            return exchange
        if isinstance(result.content, str):
            text = result.content
        else:
            try:
                text = json.dumps(
                    result.content,
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                )
            except (TypeError, ValueError):
                text = str(result.content)
        limited, truncated = truncate_tool_text(
            text,
            max_bytes=max_bytes,
            max_lines=max_lines,
            retain=retain,
        )
        if not truncated:
            return exchange
        return replace(exchange, result=replace(result, content=limited))

    return api.on_after_tool_call(limit)


__all__ = [
    "ToolArgumentError",
    "ToolDefinition",
    "ToolRegistry",
    "assistant_tool_message",
    "install_tool_limits",
    "text_tool_envelope",
    "tool_result_message",
    "truncate_tool_text",
    "validate_arguments",
]
