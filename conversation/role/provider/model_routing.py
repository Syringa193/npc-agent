"""按请求模型名路由 provider；未匹配或空模型使用默认 provider。

路由只发生在单次模型请求边界，不改变角色、历史或回合状态。before_llm_request
可以选择廉价模型处理摘要/判断，实际模型仍由 provider 响应如实报告。
"""

from __future__ import annotations

import inspect
from dataclasses import replace

from conversation.role.protocols import LLMProvider
from conversation.role.types import LLMRequest, LLMResponse


class RoutingProvider:
    """把带 model 的请求分派给命名 provider。"""

    def __init__(
        self,
        default: LLMProvider,
        routes: dict[str, LLMProvider] | None = None,
        *,
        default_model: str | None = None,
    ) -> None:
        """保存默认 provider、模型名映射与可选回退模型。"""
        self._default = default
        self._routes = dict(routes or {})
        self._default_model = default_model

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """选择 provider；未匹配模型可归一化为默认模型后转发。"""
        provider = self._routes.get(request.model)
        if provider is None:
            provider = self._default
            if self._default_model is not None:
                request = replace(request, model=self._default_model)
        return await provider.complete(request)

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
