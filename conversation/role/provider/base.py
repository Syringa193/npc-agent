"""LLM provider 抽象。agent 循环只依赖这个接口。"""

from typing import Protocol

from conversation.types import LLMRequest, LLMResponse


class LLMProvider(Protocol):
    """LLM 调用抽象；agent 循环只依赖该协议。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """发起一次非流式请求并返回完整响应。"""
        ...
