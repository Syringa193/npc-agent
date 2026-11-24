"""Provider 韧性：重试包装器 + 错误分类（借鉴 pi 的两张错误表）。

关键守卫：**不可重试表优先于可重试表**——quota/billing/auth 这类错误重试无益，
立刻抛出交给上层降级；429/5xx/断流/超时才指数退避重试。

包装器保持单次请求语义：agent 循环不知道重试存在，只看到最终成功或最终失败。
分类按异常的 status_code 属性与类型名做通用判断，不依赖具体厂商 SDK，
mock 路径零第三方依赖。
"""

from __future__ import annotations

import asyncio
import logging

from conversation.role.provider.base import LLMProvider
from conversation.types import LLMRequest, LLMResponse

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
        """按错误分类与指数退避重试 provider 调用。"""
        attempt = 0
        while True:
            try:
                return await self._provider.complete(request)
            except Exception as exc:
                if attempt >= self._max_retries or not is_retryable(exc):
                    raise
                delay = min(self._max_delay, self._base_delay * (2 ** attempt))
                log.warning(
                    "provider 瞬时失败（%s），%.2fs 后重试 %d/%d",
                    type(exc).__name__,
                    delay,
                    attempt + 1,
                    self._max_retries,
                )
                await asyncio.sleep(delay)
                attempt += 1
