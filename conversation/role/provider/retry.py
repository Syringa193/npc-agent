"""Provider 韧性：不可重试优先的错误分类与指数退避重试。

quota/billing/auth 等错误立即抛出；429、5xx、连接瞬断和超时才退避重试。
包装器保持单次请求语义，agent loop 只看到最终成功或最终失败。
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import logging
from collections.abc import AsyncIterator

from conversation.role.protocols import ProviderProtocol
from conversation.role.types import LLMRequest, LLMResponse, LLMStreamChunk

log = logging.getLogger(__name__)

# 不可重试：重试无益（鉴权/权限/请求非法/资源不存在/配额耗尽）
NON_RETRYABLE_STATUSES = frozenset({400, 401, 403, 404, 422})
NON_RETRYABLE_NAMES = (
    "authentication",
    "permission",
    "badrequest",
    "notfound",
    "invalidrequest",
    "quota",
    "billing",
    "typeerror",
    "valueerror",
    "keyerror",
    "indexerror",
    "attributeerror",
    "assertionerror",
    "notimplementederror",
)
# 可重试：瞬时故障（限流/服务端错误/超时/连接）
RETRYABLE_STATUSES = frozenset({408, 409, 425, 429, 500, 502, 503, 504})
RETRYABLE_NAMES = (
    "ratelimit",
    "timeout",
    "connection",
    "internalserver",
    "serviceunavailable",
    "apierror",
)
RETRYABLE_MESSAGE_HINTS = (
    "timeout",
    "timed out",
    "connection",
    "temporarily",
    "rate limit",
    "overloaded",
    "unavailable",
    "server error",
)


def _status_of(exc: Exception) -> int | None:
    """从异常对象或其 response 上读取 HTTP 状态码。"""
    for attr in ("status_code", "status", "http_status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    for attr in ("status_code", "status"):
        value = getattr(response, attr, None)
        if isinstance(value, int):
            return value
    return None


def is_retryable(exc: Exception) -> bool:
    """按异常显式标记、状态码、类名与消息文本判断是否值得重试。

    未知异常默认不重试，避免把编程错误当成瞬时故障；provider 可通过异常上的
    `retryable` 布尔属性覆盖判断。
    """
    explicit = getattr(exc, "retryable", None)
    if isinstance(explicit, bool):
        return explicit
    if isinstance(exc, asyncio.TimeoutError):
        return True
    status = _status_of(exc)
    if status is not None:
        if status in NON_RETRYABLE_STATUSES:
            return False
        if status in RETRYABLE_STATUSES:
            return True
    name = type(exc).__name__.lower()
    if any(token in name for token in NON_RETRYABLE_NAMES):
        return False
    if any(token in name for token in RETRYABLE_NAMES):
        return True
    message = str(exc).lower()
    if any(token in message for token in ("quota", "billing", "insufficient")):
        return False
    if any(token in message for token in RETRYABLE_MESSAGE_HINTS):
        return True
    return False


class RetryingProvider:
    """给任意 ProviderProtocol 套上分类重试；指数退避，可中断。"""

    def __init__(
        self,
        provider: ProviderProtocol,
        *,
        max_retries: int = 2,
        base_delay: float = 0.2,
        max_delay: float = 2.0,
    ) -> None:
        """包装 provider 并设置重试上限与退避参数。"""
        self._provider = provider
        self._max_retries = max(0, max_retries)
        self._base_delay = base_delay
        self._max_delay = max_delay

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """在请求总预算内按错误分类与指数退避重试同一个 LLMRequest。

        timeout_seconds 同时约束 provider 调用与退避；不可重试错误立即抛出，
        瞬时错误最多重试指定次数，预算耗尽统一转换为 TimeoutError。
        """
        loop = asyncio.get_running_loop()
        deadline = (
            loop.time() + request.timeout_seconds
            if request.timeout_seconds is not None
            else None
        )
        attempt = 0
        while True:
            remaining = (
                deadline - loop.time() if deadline is not None else None
            )
            if remaining is not None and remaining <= 0:
                raise asyncio.TimeoutError("provider 总超时")
            try:
                call = self._provider.complete(copy.deepcopy(request))
                if remaining is None:
                    return await call
                return await asyncio.wait_for(call, timeout=remaining)
            except Exception as exc:
                if attempt >= self._max_retries or not is_retryable(exc):
                    raise
                delay = min(self._max_delay, self._base_delay * (2 ** attempt))
                if deadline is not None:
                    delay = min(delay, max(0.0, deadline - loop.time()))
                    if delay <= 0:
                        raise asyncio.TimeoutError("provider 总超时") from exc
                log.warning(
                    "provider 瞬时失败（%s），%.2fs 后重试 %d/%d",
                    type(exc).__name__,
                    delay,
                    attempt + 1,
                    self._max_retries,
                )
                await asyncio.sleep(delay)
                attempt += 1

    async def stream(self, request: LLMRequest) -> AsyncIterator[LLMStreamChunk]:
        """转发内层流；流式一旦开始就不再重试，未支持时退化为完整请求。"""
        stream = getattr(self._provider, "stream", None)
        if callable(stream):
            async for chunk in stream(copy.deepcopy(request)):
                yield chunk
            return
        yield LLMStreamChunk(response=await self.complete(request))

    async def close(self) -> None:
        """关闭内层 provider；没有生命周期方法时忽略。"""
        close = getattr(self._provider, "close", None)
        if close is None:
            return
        result = close()
        if inspect.isawaitable(result):
            await result


__all__ = ["RetryingProvider", "is_retryable"]
