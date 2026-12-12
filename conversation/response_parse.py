"""conversation 层默认响应协议：模型输出解析、默认结果路由与增量台词投影。

默认实现属于对话层的回合协议；Role 只依赖 ResponseParser/ResultRouter 接口，
不拥有动作/效果注册表或它们的 schema。增量投影器只服务默认 JSON 信封，完整
校验与路由仍由 parse/route 决定。
"""

from __future__ import annotations

import json
from typing import Any

from conversation.role.protocols import ResponseParser, ResultRouter, SayProjector
from conversation.role.types import (
    HistoryEntry,
    ParsedResponse,
    ResponseParseError,
    ResultRoutingContext,
    RolePatch,
    RoleUpdate,
    StepCommands,
    ToolCall,
    TrustLevel,
    StepProduct,
)


def _strip_code_fence(raw: str) -> str:
    """剥掉 markdown 代码围栏，容忍本地模型常见的 JSON 包裹。"""
    text = raw.strip()
    if text.startswith("```"):
        if "\n" in text:
            text = text.split("\n", 1)[-1]
        else:
            text = text[3:]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    return text.strip()


class DefaultResponseParser(ResponseParser):
    """默认模型格式：JSON 信封，非结构化纯文本默认作为 say。"""

    def schema(self, tools: list[dict]) -> dict:
        """返回通用动作/效果数组、角色更新与工具的输出 schema。

        动作与效果的具体形状由 conversation 层的注册表与触发文本拥有，
        Role 只保留通用 JSON 对象数组。
        """
        tool_items = [self._tool_item(tool) for tool in tools]
        properties = {
            "say": {"type": ["string", "null"]},
            "actions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string", "minLength": 1}
                    },
                    "required": ["type"],
                    "additionalProperties": True,
                },
            },
            "effects": {
                "type": "array",
                "items": {"type": "object"},
            },
            "tools": {
                "type": "array",
                "items": self._items_schema(tool_items),
            },
            "role_updates": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "field": {"type": "string", "minLength": 1},
                        "value": {},
                    },
                    "required": ["field", "value"],
                    "additionalProperties": False,
                },
            },
        }
        return {
            "type": "object",
            "properties": properties,
            "required": ["say", "actions"],
            "additionalProperties": False,
        }

    def parse(
        self, raw: str, native_calls: tuple[ToolCall, ...] = ()
    ) -> ParsedResponse:
        """解析 JSON 信封或纯文本，并合并原生工具调用。

        纯文本默认作为 say；JSON 只包含已声明顶层字段。文本工具与 native calls
        按 call_id 合并，同 id 内容冲突则拒绝。
        """
        if native_calls and not raw.strip():
            return ParsedResponse(say=None, tool_calls=_unique_calls(native_calls))
        try:
            data = json.loads(_strip_code_fence(raw))
        except json.JSONDecodeError as exc:
            stripped = raw.strip()
            if stripped and not stripped.startswith(("{", "[", "```")):
                return ParsedResponse(say=raw, tool_calls=_unique_calls(native_calls))
            raise ResponseParseError(f"输出不是 JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ResponseParseError("输出顶层必须是 JSON 对象")
        if "say" not in data or "actions" not in data:
            raise ResponseParseError("输出必须包含 say 与 actions")
        known = {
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
        for item in actions:
            action_type = item.get("type")
            if not isinstance(action_type, str) or not action_type.strip():
                raise ResponseParseError(
                    "actions 的每一项必须包含非空 type"
                )
        effects = self._object_list(data.get("effects", []), "effects")
        role_updates = self._role_updates(data.get("role_updates", []))
        tool_calls = self._tool_calls(data.get("tools", []))
        known_calls = {call.call_id: call for call in tool_calls}
        for call in _unique_calls(native_calls):
            previous = known_calls.get(call.call_id)
            if previous is not None and previous != call:
                raise ResponseParseError("工具调用 id 对应了不同内容")
            if previous is None:
                tool_calls.append(call)
                known_calls[call.call_id] = call
        return ParsedResponse(
            say=say,
            actions=actions,
            effects=effects,
            role_updates=role_updates,
            tool_calls=tool_calls,
        )

    def stream_projection(self) -> SayProjector:
        """返回默认 JSON/纯文本增量投影器；完整提交仍由 parse 决定。"""
        return _SayStreamProjector()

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
    def _role_updates(value: Any) -> list[RoleUpdate]:
        """解析字段级角色更新；字段权限由 Manager/Role 在提交时检查。"""
        if not isinstance(value, list):
            raise ResponseParseError("role_updates 必须是数组")
        updates: list[RoleUpdate] = []
        for item in value:
            if not isinstance(item, dict):
                raise ResponseParseError("role_updates 的每一项必须是对象")
            if set(item) - {"field", "value"}:
                raise ResponseParseError("role_updates 项包含未知字段")
            field = item.get("field")
            if not isinstance(field, str) or not field:
                raise ResponseParseError("role_updates.field 必须是非空字符串")
            updates.append(RoleUpdate(field, item.get("value")))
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


class DefaultResultRouter(ResultRouter):
    """框架默认结果路由：say→history RoleUpdate + StepCommands。"""

    def route(
        self, context: ResultRoutingContext, response: ParsedResponse
    ) -> StepProduct:
        """把模型中间响应路由为 RolePatch 与 StepCommands。"""
        updates = list(response.role_updates)
        if response.say:
            updates.append(
                RoleUpdate(
                    "history",
                    HistoryEntry(
                        "speech",
                        {"text": response.say},
                        source_id=context.role_id,
                        turn_id=context.token.turn_id,
                        lane="assistant",
                        trust=TrustLevel.SYSTEM,
                        relation="self",
                    ),
                )
            )
        return StepProduct(
            role_patch=RolePatch(updates=tuple(updates)),
            commands=StepCommands(
                say=response.say,
                actions=tuple(response.actions),
                effects=tuple(response.effects),
            ),
        )


_INCOMPLETE = object()


class _SayStreamProjector:
    """从增量模型输出中投影可立即显示的顶层 say。

    纯文本响应直接输出增量；JSON 信封只在顶层 "say" 字符串值时输出。解析器
    按字符推进，完整转义序列才解码，未完成的转义或半个代码围栏留到下一块；
    动作、效果、角色更新与未知字段不在这里解释。完整校验、动作解析与提交仍由
    DefaultResponseParser.parse 在流结束时完成，因此投影不拥有任何回合事实。
    """

    _UNKNOWN = 0
    _PLAIN = 1
    _JSON = 2
    _SCAN = 0
    _STRING = 1
    _AFTER_STRING = 2
    _EXPECT_VALUE = 3
    _SAY = 4
    _ESCAPES = {
        '"': '"',
        "\\": "\\",
        "/": "/",
        "b": "\b",
        "f": "\f",
        "n": "\n",
        "r": "\r",
        "t": "\t",
    }

    def __init__(self) -> None:
        """初始化模式、扫描位置与字符串状态。"""
        self._mode = self._UNKNOWN
        self._buffer = ""
        self._pos = 0
        self._state = self._SCAN
        self._depth = 0
        self._token: list[str] = []
        self._token_depth = 0
        self._key = ""
        self._high_surrogate = 0

    def feed(self, delta: str) -> str:
        """追加一段原始输出，返回本次可安全投影的台词增量。"""
        if not delta:
            return ""
        self._buffer += delta
        if self._mode == self._UNKNOWN:
            self._detect_mode()
        if self._mode == self._UNKNOWN:
            return ""
        if self._mode == self._PLAIN:
            out = self._buffer[self._pos :]
            self._pos = len(self._buffer)
            self._trim()
            return out
        out = self._scan_json()
        self._trim()
        return out

    def _detect_mode(self) -> None:
        """按首个非空白内容决定纯文本或 JSON；围栏内容看围栏后首个字符。"""
        text = self._buffer
        start = 0
        while start < len(text) and text[start] in " \t\r\n":
            start += 1
        if start >= len(text):
            return
        if text.startswith("```", start):
            line_end = text.find("\n", start)
            if line_end < 0:
                return
            inner = line_end + 1
            probe = inner
            while probe < len(text) and text[probe] in " \t\r\n":
                probe += 1
            if probe >= len(text):
                return
            self._pos = inner
            self._mode = self._JSON if text[probe] in "{[" else self._PLAIN
            return
        # 只到了一两个反引号时还不能区分围栏与纯文本，留到下一块再判定。
        if text[start:] in ("`", "``"):
            return
        if text[start] in "{[":
            self._pos = start
            self._mode = self._JSON
            return
        self._pos = 0
        self._mode = self._PLAIN

    def _scan_json(self) -> str:
        """推进 JSON 扫描器，只返回顶层 say 字符串新增的内容。"""
        out: list[str] = []
        text = self._buffer
        while self._pos < len(text):
            ch = text[self._pos]
            if self._state == self._SCAN:
                if ch in " \t\r\n,":
                    self._pos += 1
                elif ch == '"':
                    self._token = []
                    self._token_depth = self._depth
                    self._state = self._STRING
                    self._pos += 1
                elif ch in "{[":
                    self._depth += 1
                    self._pos += 1
                elif ch in "}]":
                    self._depth = max(0, self._depth - 1)
                    self._pos += 1
                else:
                    self._pos += 1
            elif self._state == self._STRING:
                decoded, size = self._read_char(text, self._pos)
                if size == 0:
                    break
                self._pos += size
                if decoded is None:
                    self._flush_surrogate(self._token)
                    self._state = self._AFTER_STRING
                else:
                    self._append_char(self._token, decoded)
            elif self._state == self._AFTER_STRING:
                while self._pos < len(text) and text[self._pos] in " \t\r\n":
                    self._pos += 1
                if self._pos >= len(text):
                    break
                if self._token_depth == 1 and text[self._pos] == ":":
                    self._key = "".join(self._token)
                    self._state = self._EXPECT_VALUE
                    self._pos += 1
                else:
                    self._state = self._SCAN
            elif self._state == self._EXPECT_VALUE:
                while self._pos < len(text) and text[self._pos] in " \t\r\n":
                    self._pos += 1
                if self._pos >= len(text):
                    break
                if self._key == "say" and text[self._pos] == '"':
                    self._state = self._SAY
                    self._pos += 1
                elif text[self._pos] == '"':
                    self._token = []
                    self._token_depth = self._depth
                    self._state = self._STRING
                    self._pos += 1
                else:
                    self._state = self._SCAN
            else:
                decoded, size = self._read_char(text, self._pos)
                if size == 0:
                    break
                self._pos += size
                if decoded is None:
                    self._flush_surrogate(out)
                    self._state = self._SCAN
                else:
                    self._append_char(out, decoded)
        return "".join(out)

    def _read_char(self, text: str, pos: int) -> tuple[Any, int]:
        """读取字符串内一个字符；结束引号返回 None，未完成返回 size=0。"""
        ch = text[pos]
        if ch == '"':
            return None, 1
        if ch != "\\":
            return ch, 1
        if pos + 1 >= len(text):
            return _INCOMPLETE, 0
        escape = text[pos + 1]
        mapped = self._ESCAPES.get(escape)
        if mapped is not None:
            return mapped, 2
        if escape != "u":
            return escape, 2
        if pos + 6 > len(text):
            return _INCOMPLETE, 0
        raw = text[pos + 2 : pos + 6]
        if any(char not in "0123456789abcdefABCDEF" for char in raw):
            return "", 6
        return chr(int(raw, 16)), 6

    def _append_char(self, target: list[str], char: str) -> None:
        """追加解码字符，并合并跨转义块的高低位代理对。"""
        if self._high_surrogate:
            if len(char) == 1 and 0xDC00 <= ord(char) <= 0xDFFF:
                code = (
                    0x10000
                    + ((self._high_surrogate - 0xD800) << 10)
                    + (ord(char) - 0xDC00)
                )
                target.append(chr(code))
                self._high_surrogate = 0
                return
            target.append(chr(self._high_surrogate))
            self._high_surrogate = 0
        if len(char) == 1 and 0xD800 <= ord(char) <= 0xDBFF:
            self._high_surrogate = ord(char)
            return
        target.append(char)

    def _flush_surrogate(self, target: list[str]) -> None:
        """字符串结束时落单的高位代理不能丢失。"""
        if self._high_surrogate:
            target.append(chr(self._high_surrogate))
            self._high_surrogate = 0

    def _trim(self) -> None:
        """丢弃已消费前缀，保留未完成的转义与模式探测窗口。"""
        if self._pos:
            self._buffer = self._buffer[self._pos :]
            self._pos = 0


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


__all__ = [
    "DefaultResponseParser",
    "DefaultResultRouter",
]
