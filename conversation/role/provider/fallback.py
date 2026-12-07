"""Provider 回退链：按声明顺序尝试，只有首个 provider 失败才切换。

路由顺序由装配方给出，天然表达会话偏好与配置默认；请求里的显式模型名匹配
某个路由时，该路由优先，其余路由仍保留为回退。每次尝试都先按目标 provider
能力收敛请求。流式输出一旦开始就绝不切换，避免把两个模型的前缀拼在一起。
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, replace

from conversation.role.protocols import ProviderProtocol
from conversation.role.context.token_counter import HeuristicTokenCounter
from conversation.role.types import (
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
    ProviderCapabilities,
)

from .capabilities import prepare_request
from .retry import is_fallback_eligible


@dataclass(frozen=True)
class ProviderRoute:
    """回退链中的一个 provider，以及可选的模型名与能力覆盖。"""

    provider: ProviderProtocol
    model: str = ""
    capabilities: ProviderCapabilities | None = None


class FallbackProvider:
    """按顺序尝试多个 provider，并在失败时切换到下一个。"""

    def __init__(
        self,
        routes: Sequence[ProviderRoute],
        *,
        default_model: str | None = None,
        fallback_on: Callable[[Exception], bool] | None = None,
        token_counter: HeuristicTokenCounter | None = None,
    ) -> None:
        """保存有序路由、默认模型、回退判定与 token 估算器。"""
        if not routes:
            raise ValueError("provider 回退链至少需要一个路由")
        self._routes = tuple(routes)
        self._default_model = default_model
        self._fallback_on = fallback_on or is_fallback_eligible
        self._token_counter = token_counter

    @property
    def capabilities(self) -> ProviderCapabilities | None:
        """回退链能力异构，不声明统一能力；裁剪在每次尝试前按路由各自执行。

        外层包装器读到 None 时保持原请求，工具历史降级与窗口裁剪由
        `_prepare` 按命中路由的能力声明完成，不会因再包装而丢失。
        """
        return None

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """按显式模型优先的顺序请求；失败且可回退时尝试下一个路由。"""
        routes = self._ordered(request)
        for index, route in enumerate(routes):
            try:
                prepared = self._prepare(route, request)
                return await route.provider.complete(prepared)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if index == len(routes) - 1 or not self._fallback_on(exc):
                    raise
        raise RuntimeError("provider 回退链没有可用路由")

    async def stream(self, request: LLMRequest) -> AsyncIterator[LLMStreamChunk]:
        """流式请求在首个块之前允许回退；已产出内容后只向上抛错。"""
        routes = self._ordered(request)
        last_error: Exception | None = None
        for index, route in enumerate(routes):
            try:
                prepared = self._prepare(route, request)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if index == len(routes) - 1 or not self._fallback_on(exc):
                    raise
                last_error = exc
                continue
            stream = getattr(route.provider, "stream", None)
            if not callable(stream):
                try:
                    response = await route.provider.complete(prepared)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if index == len(routes) - 1 or not self._fallback_on(exc):
                        raise
                    last_error = exc
                    continue
                yield LLMStreamChunk(response=response)
                return
            started = False
            try:
                async for chunk in stream(prepared):
                    started = True
                    yield chunk
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if started or not self._fallback_on(exc):
                    raise
                last_error = exc
        if last_error is not None:
            raise last_error
        raise RuntimeError("provider 回退链没有可用路由")

    async def close(self) -> None:
        """关闭链中所有 provider；同一实例只关闭一次。"""
        seen: set[int] = set()
        for route in self._routes:
            provider = route.provider
            if id(provider) in seen:
                continue
            seen.add(id(provider))
            close = getattr(provider, "close", None)
            if close is None:
                continue
            result = close()
            if inspect.isawaitable(result):
                await result

    def _ordered(self, request: LLMRequest) -> list[ProviderRoute]:
        """把显式模型命中的路由提到最前，其余保持装配顺序。"""
        if not request.model:
            return list(self._routes)
        for index, route in enumerate(self._routes):
            if route.model and route.model == request.model:
                return [route, *self._routes[:index], *self._routes[index + 1 :]]
        return list(self._routes)

    def _prepare(self, route: ProviderRoute, request: LLMRequest) -> LLMRequest:
        """为单个路由选择模型并应用其能力约束。"""
        explicit = bool(request.model and route.model == request.model)
        model = (
            request.model
            if explicit
            else route.model or self._default_model or request.model
        )
        prepared = replace(request, model=model)
        capabilities = route.capabilities or getattr(
            route.provider, "capabilities", None
        )
        return prepare_request(
            prepared,
            capabilities,
            token_counter=self._token_counter,
        )


__all__ = ["FallbackProvider", "ProviderRoute"]
