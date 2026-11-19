"""LLM 中性数据契约。provider 适配负责与厂商 SDK 互转。

放在 shared 是因为观测事件（LLMResponseReceived）与上下文块都引用这些类型。
"""

from dataclasses import dataclass, field

from npc_agent.shared.tool_contracts import ToolCall


@dataclass(frozen=True)
class Message:
    """一条对话消息。role: "system" | "user" | "assistant" | "tool"。

    tool_calls/tool_call_id 仅原生 function calling 用；JSON-in-text 路径留空。
    """

    role: str
    content: str
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None


@dataclass
class LLMRequest:
    messages: list[Message]
    temperature: float = 0.7
    # 总超时预算（秒）；由 agent 循环用 asyncio.wait_for 强制执行，provider 可忽略
    timeout_seconds: float | None = None
    # 原生 function calling 的工具 schema（可选）；为空则走 JSON-in-text
    tools: list[dict] | None = None


@dataclass
class LLMResponse:
    text: str
    model: str = ""
    # provider 报告的 token 用量（含缓存命中信息），仅用于观测，不影响逻辑
    usage: dict = field(default_factory=dict)
    # 原生 function calling 解析出的工具调用；JSON-in-text 路径为空
    tool_calls: list[ToolCall] = field(default_factory=list)
