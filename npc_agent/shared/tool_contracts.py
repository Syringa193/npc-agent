"""工具调用契约：agent 循环与外部能力之间的中性请求/结果。

工具网关由 Pipeline 注入；角色/循环只描述“要调什么”，不直接接触
游戏适配器。只读工具应走输入侧，有副作用的工具应走输出侧或专用网关。
"""

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    ok: bool
    content: Any = None
    error: str = ""
    side_effect: bool = False


@dataclass(frozen=True)
class ToolCallContext:
    """`before_tool_call` 闸门载荷。"""

    role_id: str
    call: ToolCall


@dataclass(frozen=True)
class ToolExchange:
    """`after_tool_call` 转换钩子的载荷：角色、调用与结果。"""

    role_id: str
    call: ToolCall
    result: ToolResult


class ToolGateway(Protocol):
    async def execute(self, call: ToolCall, role_id: str) -> ToolResult: ...
