"""会议实验场景：双会并行、外界剪边、私有可见性与跨会话隔离。"""

import asyncio
import json
import re
import tempfile

from conversation.extension.meeting import (
    MeetingActCommitted,
    MeetingLimits,
    MeetingPolicy,
    MeetingRequest,
    MeetingRuntime,
    MeetingTurn,
)
from conversation.turn_events import HistoryCommitted
from conversation.role.types import LLMRequest, LLMResponse

from tests.support.harness import build


class TopicProvider:
    """按会议主题生成可追踪发言。"""

    def __init__(self) -> None:
        """初始化调用计数与锁。"""
        self.calls = 0
        self._lock = asyncio.Lock()

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回带主题的 JSON 发言。"""
        content = "\n".join(message.content for message in request.messages)
        topics = re.findall(r"会议主题：([^\n]+)", content)
        topic = topics[-1] if topics else "未知主题"
        async with self._lock:
            self.calls += 1
            call_no = self.calls
        return LLMResponse(
            text=json.dumps(
                {"say": f"{topic}·发言{call_no}", "actions": []},
                ensure_ascii=False,
            )
        )


def _private_floor(view, candidates):
    """首轮公开，后续发言只对发言者可见。"""
    members = view.snapshot.members
    visible = members if not view.snapshot.acts else (candidates[0],)
    return MeetingTurn(candidates[0], members, visible)


async def run() -> dict:
    """运行双会议实验并验证路由、可见性与会话隔离。"""
    with tempfile.TemporaryDirectory() as directory:
        provider = TopicProvider()
        h = await build(
            provider,
            save_dir=directory,
            content_dir="tests/content/greyhaven",
            runtime_cls=MeetingRuntime,
        )
        h.pipeline.runtime.register_meeting_policy(
            "private", MeetingPolicy(floor=_private_floor)
        )
        edge_decisions = []
        committed = []

        async def decide_edge(event: MeetingActCommitted) -> None:
            """外界根据公开剧情决定剪断镇长与证人的会话边。"""
            if event.act.meeting_id != "meeting:a" or event.act.speaker_id != "aldric":
                return
            edge_decisions.append(event.act.act_id)
            await h.pipeline.runtime.cut_meeting_edge(
                event.act.meeting_id,
                event.act.speaker_id,
                "eileen",
                "外界决定保密",
            )

        def record_commit(event: HistoryCommitted) -> None:
            """记录会议提交触发元数据。"""
            if event.trigger.meta.get("meeting_id") == "meeting:a":
                committed.append(event)

        h.events.on_event(MeetingActCommitted, decide_edge)
        h.events.on_event(HistoryCommitted, record_commit)
        try:
            first, second = await asyncio.gather(
                h.pipeline.submit(
                    MeetingRequest(
                        ("aldric", "eileen", "mara"),
                        "雾港集结",
                        "meeting:a",
                        limits=MeetingLimits(max_acts=3, timeout_seconds=5),
                        policy="private",
                    )
                ),
                h.pipeline.submit(
                    MeetingRequest(
                        ("garen", "lea", "roy"),
                        "北境巡逻",
                        "meeting:b",
                        limits=MeetingLimits(max_acts=3, timeout_seconds=5),
                    )
                ),
            )
            assert first.status == "completed", first
            assert second.status == "completed", second
            assert len(first.acts) == 3, first
            assert len(second.acts) == 3, second
            assert all("雾港集结" in act.say for act in first.acts)
            assert all("北境巡逻" in act.say for act in second.acts)
            assert len(edge_decisions) == 1, edge_decisions

            eileen_texts = [
                entry.payload.get("text", "")
                for entry in h.pipeline.get_role_history("eileen")
                if entry.kind in {"speech", "action", "silence"}
            ]
            mara_texts = [
                entry.payload.get("text", "")
                for entry in h.pipeline.get_role_history("mara")
                if entry.kind in {"speech", "action", "silence"}
            ]
            garen_texts = [
                entry.payload.get("text", "")
                for entry in h.pipeline.get_role_history("garen")
                if entry.kind in {"speech", "action", "silence"}
            ]
            assert not any(first.acts[0].say in text for text in eileen_texts)
            assert any(first.acts[0].say in text for text in mara_texts)
            assert any(second.acts[1].say in text for text in garen_texts)
            assert any(second.acts[2].say in text for text in garen_texts)
            assert committed[1].trigger.meta["depends_on"] == (
                committed[0].turn_id,
            )
            return {
                "first_meeting": [act.say for act in first.acts],
                "second_meeting": [act.say for act in second.acts],
                "external_edge_decisions": len(edge_decisions),
                "private_projection_verified": True,
                "cross_session_isolation_verified": True,
            }
        finally:
            await h.pipeline.close()
