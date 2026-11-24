"""extension 试点：会议扩展在既有框架上编排多角色依次发言。"""

import asyncio
import tempfile
import unittest

from conversation.extension.meeting import MeetingRequest, MeetingRuntime
from conversation.runtime import ConversationRuntime
from conversation.types import LLMRequest, LLMResponse
from tests.support.harness import build


class NumberedProvider:
    """每次返回递增发言，便于断言会议顺序。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回一句带序号的发言。"""
        self.calls += 1
        return LLMResponse(
            text=f'{{"say": "发言{self.calls}", "actions": []}}'
        )


class MeetingExtensionTest(unittest.IsolatedAsyncioTestCase):
    """复杂扩展通过子类覆盖钩子，不修改 runtime/graph/role。"""

    async def test_meeting_runs_in_order_and_shares_transcript(self):
        """参与者按顺序发言，后发言者能看到此前记录。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build(
                NumberedProvider(),
                save_dir=directory,
                runtime_cls=MeetingRuntime,
                graph_edit=lambda channels: channels.remove(
                    "elder", "blacksmith"
                ),
            )
            self.assertIsInstance(h.pipeline.runtime, MeetingRuntime)
            self.assertIsInstance(
                h.pipeline.runtime, ConversationRuntime
            )
            transcript = await h.pipeline.submit(
                MeetingRequest(("blacksmith", "elder"), "汤姆失踪")
            )
            self.assertEqual(
                transcript, ["blacksmith: 发言1", "elder: 发言2"]
            )
            observations = [
                entry.payload.get("text", "")
                for entry in h.pipeline.get_role_history("elder")
                if entry.kind == "observation"
            ]
            self.assertTrue(
                any("blacksmith: 发言1" in text for text in observations)
            )
            await h.pipeline.wait_idle()

    async def test_concurrent_meetings_keep_separate_transcripts(self):
        """并发会议按会话隔离记录，结束后侧表清理。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build(
                NumberedProvider(),
                save_dir=directory,
                runtime_cls=MeetingRuntime,
            )
            first, second = await asyncio.gather(
                h.pipeline.submit(
                    MeetingRequest(
                        ("blacksmith", "elder"), "议题一", "meeting:1"
                    )
                ),
                h.pipeline.submit(
                    MeetingRequest(
                        ("elder", "blacksmith"), "议题二", "meeting:2"
                    )
                ),
            )
            self.assertEqual(len(first), 2)
            self.assertEqual(len(second), 2)
            self.assertTrue(set(first).isdisjoint(second))
            self.assertIsNone(h.pipeline.runtime.meeting_session("meeting:1"))
            self.assertIsNone(h.pipeline.runtime.meeting_session("meeting:2"))


if __name__ == "__main__":
    unittest.main()
