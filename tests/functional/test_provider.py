"""Provider 韧性：错误分类（不可重试优先）与指数退避重试。"""

import unittest

from conversation.role.provider.retry import RetryingProvider, is_retryable
from conversation.types import LLMRequest, LLMResponse


class StatusError(Exception):
    """模拟带 HTTP 状态码的 provider 错误。"""

    def __init__(self, status: int) -> None:
        """保存模拟的 HTTP 状态码。"""
        super().__init__(f"status {status}")
        self.status_code = status


class ClassificationTest(unittest.TestCase):
    """provider 错误是否可重试的分类。"""

    def test_non_retryable_statuses(self):
        """客户端错误状态不可重试。"""
        for s in (400, 401, 403, 404, 422):
            self.assertFalse(is_retryable(StatusError(s)))

    def test_retryable_statuses(self):
        """限流与服务端错误可重试。"""
        for s in (429, 500, 502, 503):
            self.assertTrue(is_retryable(StatusError(s)))

    def test_quota_message_non_retryable(self):
        """额度耗尽消息不可重试。"""
        self.assertFalse(is_retryable(Exception("insufficient quota")))

    def test_unknown_transient_retryable(self):
        """未知连接瞬断默认可重试。"""
        self.assertTrue(is_retryable(Exception("connection reset")))

    def test_programming_errors_not_retryable(self):
        """编程错误不可重试。"""
        self.assertFalse(is_retryable(TypeError("bad shape")))
        self.assertFalse(is_retryable(ValueError("bad value")))


class RetryingProviderTest(unittest.IsolatedAsyncioTestCase):
    """重试包装器行为。"""

    async def test_retries_then_succeeds(self):
        """连续瞬时失败后成功。"""
        calls = {"n": 0}

        class Flaky:
            """前两次 503，第三次成功的 provider。"""

            async def complete(self, request):
                """模拟不稳定服务。"""
                calls["n"] += 1
                if calls["n"] < 3:
                    raise StatusError(503)
                return LLMResponse(text="ok")

        provider = RetryingProvider(Flaky(), max_retries=3, base_delay=0.001)
        resp = await provider.complete(LLMRequest(messages=[]))
        self.assertEqual(resp.text, "ok")
        self.assertEqual(calls["n"], 3)

    async def test_non_retryable_raises_immediately(self):
        """不可重试错误只调用一次。"""
        calls = {"n": 0}

        class Auth:
            """始终返回 401 的 provider。"""

            async def complete(self, request):
                """模拟认证失败。"""
                calls["n"] += 1
                raise StatusError(401)

        provider = RetryingProvider(Auth(), max_retries=3, base_delay=0.001)
        with self.assertRaises(StatusError):
            await provider.complete(LLMRequest(messages=[]))
        self.assertEqual(calls["n"], 1)


if __name__ == "__main__":
    unittest.main()
