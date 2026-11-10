"""LLM 中性数据契约。provider 适配负责与厂商 SDK 互转。

放在 shared 是因为观测事件（LLMResponseReceived）与上下文块都引用这些类型。
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Message:
    """一条对话消息。role: "system" | "user" | "assistant"。"""

    role: str
    content: str


@dataclass
class LLMRequest:
    messages: list[Message]
    temperature: float = 0.7


@dataclass
class LLMResponse:
    text: str
    model: str = ""
    # provider 报告的 token 用量（含缓存命中信息），仅用于观测，不影响逻辑
    usage: dict = field(default_factory=dict)