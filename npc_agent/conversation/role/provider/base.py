"""LLM provider 抽象。agent 循环只依赖这个接口。"""

from typing import Protocol

from npc_agent.shared.llm_messages import LLMRequest, LLMResponse


class LLMProvider(Protocol):
    async def complete(self, request: LLMRequest) -> LLMResponse: ...
