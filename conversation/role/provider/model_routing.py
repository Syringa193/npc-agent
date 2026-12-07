"""按请求模型名路由 provider；未匹配或空模型使用默认 provider。

路由只发生在单次模型请求边界，不改变角色、历史或回合状态。before_llm_request
可以选择廉价模型处理摘要/判断，实际模型仍由 provider 响应如实报告。后续接入
其它模型提供商时，只需把模型名映射到对应 provider，不改 Role 或 Agent 流程。
"""

from __future__ import annotations

import inspect
from collections.abc import AsyncIterator
from dataclasses import replace

from conversation.role.protocols import ProviderProtocol
from conversation.role.types import (
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
    ProviderCapabilities,
)


class RoutingProvider:
    """把带 model 的请求分派给命名 provider。"""

    def __init__(
        self,
        default: ProviderProtocol,
        routes: dict[str, ProviderProtocol] | None = None,
        *,
        default_model: str | None = None,
    ) -> None:
        """保存默认 provider、模型名映射与可选回退模型。"""
        self._default = default
        self._routes = dict(routes or {})
        self._default_model = default_model

    @property
    def capabilities(self) -> ProviderCapabilities | None:
        """透传默认 provider 的能力声明，供外层包装器裁剪。

        路由目标能力异构时，装配方应按路由各自声明并裁剪；本属性只保证
        再包装（如 RetryingProvider）时能力声明不丢失。
        """
        return getattr(self._default, "capabilities", None)

    def _select(
        self, request: LLMRequest
    ) -> tuple[ProviderProtocol, LLMRequest]:
        """选择 provider，并在需要时把空/未匹配模型归一化为默认模型。"""
        provider = self._routes.get(request.model)
        if provider is not None:
            return provider, request
        if self._default_model is not None:
            request = replace(request, model=self._default_model)
        return self._default, request

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """选择 provider；未匹配模型可归一化为默认模型后转发。"""
        provider, selected = self._select(request)
        return await provider.complete(selected)

    async def stream(self, request: LLMRequest) -> AsyncIterator[LLMStreamChunk]:
        """按选定 provider 转发流；内层不支持流式时退化为单个完整块。"""
        provider, selected = self._select(request)
        stream = getattr(provider, "stream", None)
        if callable(stream):
            async for chunk in stream(selected):
                yield chunk
            return
        yield LLMStreamChunk(response=await provider.complete(selected))

    async def close(self) -> None:
        """关闭默认与路由中的 provider；同一实例只关闭一次。"""
        providers = [self._default, *self._routes.values()]
        seen: set[int] = set()
        for provider in providers:
            if id(provider) in seen:
                continue
            seen.add(id(provider))
            close = getattr(provider, "close", None)
            if close is None:
                continue
            result = close()
            if inspect.isawaitable(result):
                await result


__all__ = ["RoutingProvider"]
