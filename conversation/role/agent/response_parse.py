"""模型输出格式 parser：默认 JSON 信封、纯文本台词与原生工具调用归一。

parser 只拥有格式解析和 schema，不决定历史、角色更新或对外执行；动作、效果与
角色更新规格原样进入 ModelResponse，由 Runtime 或 Role 使用各自注册项解析。
"""

from __future__ import annotations

import json
from typing import Any

from conversation.role.types import (
    ModelResponse,
    ResponseParseError,
    RoleUpdate,
    ToolCall,
)

MODEL_OUTPUT_VERSION = 1


def strip_code_fence(raw: str) -> str:
    """剥掉 markdown 代码围栏，容忍本地模型常见的 JSON 包裹。"""
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    return text.strip()


class DefaultResponseParse:
    """默认模型格式：带版本 JSON 信封，非结构化纯文本默认作为 say。"""

    def schema(
        self,
        actions: dict[str, dict],
        effects: dict[str, dict],
        role_updates: dict[str, dict],
        tools: list[dict],
    ) -> dict:
        """返回与 parse 一致的完整 JSON schema。"""
        action_items = [
            self._typed_item("type", name, schema)
            for name, schema in actions.items()
        ]
        effect_items = [
            self._typed_item("kind", name, schema)
            for name, schema in effects.items()
        ]
        update_items = [
            self._typed_item(
                "kind",
                name,
                {
                    "type": "object",
                    "properties": {"data": schema},
                    "required": ["data"],
                    "additionalProperties": False,
                },
            )
            for name, schema in role_updates.items()
        ]
        tool_items = [self._tool_item(tool) for tool in tools]
        properties = {
            "version": {"const": MODEL_OUTPUT_VERSION},
            "say": {"type": ["string", "null"]},
            "actions": {
                "type": "array",
                "items": self._items_schema(action_items),
            },
            "effects": {
                "type": "array",
                "items": self._items_schema(effect_items),
            },
            "tools": {
                "type": "array",
                "items": self._items_schema(tool_items),
            },
        }
        if update_items:
            properties["role_updates"] = {
                "type": "array",
                "items": self._items_schema(update_items),
            }
        return {
            "type": "object",
            "properties": properties,
            "required": ["version", "say", "actions"],
            "additionalProperties": False,
        }

    def parse(
        self, raw: str, native_calls: tuple[ToolCall, ...] = ()
    ) -> ModelResponse:
        """解析 JSON 信封或纯文本，并合并原生工具调用。

        纯文本默认作为 say；JSON 必须带当前版本且只包含已声明顶层字段。文本工具与
        native calls 按 call_id 合并，同 id 内容冲突则拒绝。
        """
        if native_calls and not raw.strip():
            return ModelResponse(say=None, tool_calls=_unique_calls(native_calls))
        try:
            data = json.loads(strip_code_fence(raw))
        except json.JSONDecodeError as exc:
            stripped = raw.strip()
            if stripped and not stripped.startswith(("{", "[", "```")):
                return ModelResponse(say=raw, tool_calls=_unique_calls(native_calls))
            raise ResponseParseError(f"输出不是 JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ResponseParseError("输出顶层必须是 JSON 对象")
        if "say" not in data or "actions" not in data:
            raise ResponseParseError("输出必须包含 say 与 actions")
        version = data.get("version")
        if (
            isinstance(version, bool)
            or not isinstance(version, int)
            or version != MODEL_OUTPUT_VERSION
        ):
            raise ResponseParseError(
                f"输出版本必须是 {MODEL_OUTPUT_VERSION}"
            )
        known = {
            "version",
            "say",
            "actions",
            "effects",
            "role_updates",
            "tools",
        }
        unknown = set(data) - known
        if unknown:
            raise ResponseParseError(
                f"未知输出字段: {', '.join(sorted(unknown))}"
            )

        say = data.get("say")
        if say is not None and not isinstance(say, str):
            raise ResponseParseError("say 必须是字符串")
        actions = self._object_list(data.get("actions"), "actions")
        effects = self._object_list(data.get("effects", []), "effects")
        role_updates = self._role_updates(
            data.get("role_updates", []),
            self._allowed_update_kinds,
        )
        tool_calls = self._tool_calls(data.get("tools", []))
        known_calls = {call.call_id: call for call in tool_calls}
        for call in _unique_calls(native_calls):
            previous = known_calls.get(call.call_id)
            if previous is not None and previous != call:
                raise ResponseParseError("工具调用 id 对应了不同内容")
            if previous is None:
                tool_calls.append(call)
                known_calls[call.call_id] = call
        return ModelResponse(
            say=say,
            actions=actions,
            effects=effects,
            role_updates=role_updates,
            tool_calls=tool_calls,
        )

    _allowed_update_kinds: frozenset[str] = frozenset()

    def set_allowed_update_kinds(self, kinds: tuple[str, ...]) -> None:
        """设置当前角色允许模型声明的更新种类。"""
        self._allowed_update_kinds = frozenset(kinds)

    @staticmethod
    def _typed_item(key: str, name: str, schema: dict) -> dict:
        """把注册项字段 schema 与稳定类型字段组合成合法 item schema。"""
        properties = {**schema.get("properties", {}), key: {"const": name}}
        required = list(dict.fromkeys([key, *schema.get("required", ())]))
        return {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": schema.get("additionalProperties", True),
        }

    @staticmethod
    def _tool_item(tool: dict) -> dict:
        """把 OpenAI 工具 schema 转成文本工具信封 schema。"""
        function = tool.get("function", {})
        name = function.get("name", "")
        return {
            "type": "object",
            "properties": {
                "name": {"const": name},
                "arguments": function.get(
                    "parameters", {"type": "object", "properties": {}}
                ),
                "call_id": {"type": "string", "minLength": 1},
            },
            "required": ["name", "arguments"],
            "additionalProperties": False,
        }

    @staticmethod
    def _items_schema(items: list[dict]) -> dict:
        """为空数组族提供通用对象，否则返回稳定 anyOf。"""
        if not items:
            return {"type": "object"}
        return {"anyOf": items}

    @staticmethod
    def _object_list(value: Any, label: str) -> list[dict[str, Any]]:
        """校验并复制模型规格数组。"""
        if not isinstance(value, list):
            raise ResponseParseError(f"{label} 必须是数组")
        if not all(isinstance(item, dict) for item in value):
            raise ResponseParseError(f"{label} 的每一项必须是对象")
        return [dict(item) for item in value]

    @staticmethod
    def _role_updates(value: Any, allowed: frozenset[str]) -> list[RoleUpdate]:
        """解析角色更新并拒绝未开放种类。"""
        if not isinstance(value, list):
            raise ResponseParseError("role_updates 必须是数组")
        updates: list[RoleUpdate] = []
        for item in value:
            if not isinstance(item, dict):
                raise ResponseParseError("role_updates 的每一项必须是对象")
            if set(item) - {"kind", "data"}:
                raise ResponseParseError("role_updates 项包含未知字段")
            kind = item.get("kind")
            data = item.get("data", {})
            if kind not in allowed:
                raise ResponseParseError(f"未知模型角色更新: {kind}")
            if not isinstance(data, dict):
                raise ResponseParseError("角色更新 data 必须是对象")
            updates.append(RoleUpdate(str(kind), dict(data)))
        return updates

    @staticmethod
    def _tool_calls(value: Any) -> list[ToolCall]:
        """解析文本工具信封，参数必须保持对象形状。"""
        if not isinstance(value, list):
            raise ResponseParseError("tools 必须是数组")
        calls: list[ToolCall] = []
        used_ids: set[str] = set()
        for index, item in enumerate(value):
            if not isinstance(item, dict):
                raise ResponseParseError(f"工具调用必须是对象: {item!r}")
            name = item.get("name")
            arguments = item.get("arguments")
            if arguments is None:
                arguments = {}
            if not isinstance(name, str) or not name:
                raise ResponseParseError(f"工具名必须是非空字符串: {item!r}")
            if not isinstance(arguments, dict):
                raise ResponseParseError(f"工具参数必须是对象: {item!r}")
            explicit_id = item.get("call_id")
            if explicit_id is not None and (
                not isinstance(explicit_id, str) or not explicit_id
            ):
                raise ResponseParseError("工具 call_id 必须是非空字符串")
            call_id = explicit_id or f"tool:{index}"
            if call_id in used_ids and explicit_id:
                raise ResponseParseError(f"重复的工具调用 id: {call_id}")
            while call_id in used_ids:
                call_id = f"{call_id}:{index}"
            used_ids.add(call_id)
            calls.append(
                ToolCall(
                    call_id=call_id,
                    name=name,
                    arguments=dict(arguments),
                )
            )
        return calls


def _unique_calls(calls: tuple[ToolCall, ...] | list[ToolCall]) -> list[ToolCall]:
    """拒绝重复调用 id，避免原生工具协议出现歧义回填。"""
    seen: set[str] = set()
    result: list[ToolCall] = []
    for call in calls:
        if call.call_id in seen:
            raise ResponseParseError(f"重复的工具调用 id: {call.call_id}")
        seen.add(call.call_id)
        result.append(call)
    return result


__all__ = ["DefaultResponseParse", "MODEL_OUTPUT_VERSION", "strip_code_fence"]
