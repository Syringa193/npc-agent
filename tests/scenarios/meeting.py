"""多角色会议场景：结构化发言、私有可见性与因果顺序。"""

import tempfile

from conversation.extension.meeting import (
    MeetingPolicy,
    MeetingRequest,
    MeetingRuntime,
    MeetingTurn,
)
from tests.support.fakes import NumberedProvider
from tests.support.harness import build


def _floor(view, candidates):
    """首轮公开，后续发言仅发言者可见。"""
    members = view.snapshot.members
    visible = members if not view.snapshot.acts else (candidates[0],)
    return MeetingTurn(candidates[0], members, visible)


async def run() -> dict:
    """运行一场三角色会议并验证私有知识边界。"""
    with tempfile.TemporaryDirectory() as directory:
        provider = NumberedProvider()
        h = await build(
            provider,
            save_dir=directory,
            content_dir="tests/content/greyhaven",
            runtime_cls=MeetingRuntime,
        )
        h.pipeline.runtime.register_meeting_policy(
            "private", MeetingPolicy(floor=_floor)
        )
        try:
            result = await h.pipeline.submit(
                MeetingRequest(
                    ("aldric", "eileen", "mara"),
                    "灰港会议",
                    "meeting:scenario",
                    policy="private",
                )
            )
            assert result.status == "completed", result
            assert [act.say for act in result.acts] == ["发言1", "发言2", "发言3"]
            aldric_texts = [
                entry.payload.get("text", "")
                for entry in h.pipeline.get_role_history("aldric")
                if entry.kind in {"speech", "action", "silence"}
            ]
            eileen_texts = [
                entry.payload.get("text", "")
                for entry in h.pipeline.get_role_history("eileen")
                if entry.kind in {"speech", "action", "silence"}
            ]
            assert not any("发言2" in text for text in aldric_texts)
            assert not any("发言3" in text for text in aldric_texts)
            assert not any("发言3" in text for text in eileen_texts)
            return {
                "status": result.status,
                "acts": [
                    {
                        "speaker": act.speaker_id,
                        "say": act.say,
                        "visible_to": act.visible_to,
                    }
                    for act in result.acts
                ],
                "private_projection_verified": True,
            }
        finally:
            await h.pipeline.close()
