"""Provider 韧性：错误分类（不可重试优先）与指数退避重试。"""

import unittest

from npc_agent.conversation.role.provider.retry import RetryingProvider, is_retryable
from npc_agent.shared.llm_messages import LLMRequest, LLMResponse


class _StatusError(Exception):
    def __init__(self, status):
        super().__init__(f"status {status}")
        self.status_code = status


class ClassificationTest(unittest.TestCase):
    def test_non_retryable_statuses(self):
        for s in (400, 401, 403, 404, 422):
            self.assertFalse(is_retryable(_StatusError(s)))

    def test_retryable_statuses(self):
        for s in (429, 500, 502, 503):
            self.assertTrue(is_retryable(_StatusError(s)))

    def test_quota_message_non_retryable(self):
        self.assertFalse(is_retryable(Exception("insufficient quota")))

    def test_unknown_transient_retryable(self):
        self.assertTrue(is_retryable(Exception("connection reset")))


class RetryingProviderTest(unittest.IsolatedAsyncioTestCase):
    async def test_retries_then_succeeds(self):
        calls = {"n": 0}

        class Flaky:
            async def complete(self, request):
                calls["n"] += 1
                if calls["n"] < 3:
                    raise _StatusError(503)
                return LLMResponse(text="ok")

        provider = RetryingProvider(Flaky(), max_retries=3, base_delay=0.001)
        resp = await provider.complete(LLMRequest(messages=[]))
        self.assertEqual(resp.text, "ok")
        self.assertEqual(calls["n"], 3)

    async def test_non_retryable_raises_immediately(self):
        calls = {"n": 0}

        class Auth:
            async def complete(self, request):
                calls["n"] += 1
                raise _StatusError(401)

        provider = RetryingProvider(Auth(), max_retries=3, base_delay=0.001)
        with self.assertRaises(_StatusError):
            await provider.complete(LLMRequest(messages=[]))
        self.assertEqual(calls["n"], 1)


if __name__ == "__main__":
    unittest.main()