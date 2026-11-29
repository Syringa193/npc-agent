"""Provider 韧性：不可重试优先的错误分类与指数退避重试。

quota/billing/auth 等错误立即抛出；429、5xx、连接瞬断和超时才退避重试。
包装器保持单次请求语义，agent loop 只看到最终成功或最终失败。
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import logging

from conversation.role.protocols import LLMProvider
from conversation.role.types import LLMRequest, LLMResponse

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


def _status_of(exc: Exception) -> int | None:
    """从异常对象上读取 HTTP 状态码。"""
    for attr in ("status_code", "status", "http_status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    return None


def is_retryable(exc: Exception) -> bool:
    """不可重试表优先；其次可重试表；未知瞬时错误默认可重试（有次数上限）。"""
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
    # 配额耗尽常以消息文本表达，无状态码时兜底识别
    message = str(exc).lower()
    if "quota" in message or "billing" in message or "insufficient" in message:
        return False
    return True


class RetryingProvider:
    """给任意 LLMProvider 套上分类重试；指数退避，可中断。"""

    def __init__(
        self,
        provider: LLMProvider,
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

    async def close(self) -> None:
        """关闭内层 provider；没有生命周期方法时忽略。"""
        close = getattr(self._provider, "close", None)
        if close is None:
            return
        result = close()
        if inspect.isawaitable(result):
            await result
