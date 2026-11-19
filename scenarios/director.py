"""场景 3：A/B 多轮对话——波前图自动传播驱动。

不再需要游戏侧人肉导演循环：只要 elder↔blacksmith 有 can_activate 通道，
一句玩家输入就会沿图自动互聊；模型沉默时分支自然终止。步数预算兜底防死循环。
"""

import tempfile

from npc_agent.inbound import direct_event
from npc_agent.shared.llm_messages import LLMRequest, LLMResponse
from npc_agent.shared.turn import TurnCompleted

from .harness import build


class ScriptedProvider:
    """按顺序给台词；用尽后沉默，让传播自然收口。"""

    def __init__(self, lines: list[str]) -> None:
        self.lines = list(lines)
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        if self.calls < len(self.lines):
            line = self.lines[self.calls]
            text = '{"say": "%s", "actions": []}' % line
        else:
            text = '{"say": null, "actions": []}'
        self.calls += 1
        return LLMResponse(text=text, model="scenario")


async def run() -> dict:
    with tempfile.TemporaryDirectory() as d:
        provider = ScriptedProvider(
            [
                "汤姆说想去村北看看。",
                "村北？那是禁忌森林的方向。",
                "我只是转述他的话。",
                "我会去北边看看。",
            ]
        )

        def edit(channels):
            channels.add("elder", "blacksmith", can_activate=True)
            channels.add("blacksmith", "elder", can_activate=True)

        h = await build(
            provider,
            save_dir=d,
            activation_overrides={
                "blacksmith": {"threshold": 0.5, "cooldown_seconds": 0},
                "elder": {"threshold": 0.5, "cooldown_seconds": 0},
            },
            graph_edit=edit,
        )
        spoken: list[str] = []

        async def record(event: TurnCompleted) -> None:
            if event.result.spoke:
                spoken.append(event.role_id)

        h.events.on_event(TurnCompleted, record)

        first = await h.pipeline.submit(direct_event("elder", "汤姆失踪前说过什么？"))
        assert first is not None and first.response.say

        # 一句输入自动驱动多轮：4 句话 + 1 次沉默收口
        assert provider.calls == 5, provider.calls
        speakers = spoken
        assert speakers == ["elder", "blacksmith", "elder", "blacksmith"], speakers

        return {
            "transcript": speakers,
            "auto_rounds": len(speakers),
            "llm_calls": provider.calls,
            "wavefront_steps": h.pipeline.runtime.scheduler.steps,
            "note": "多轮由波前图自动传播驱动；沉默自然终止，无需外部导演",
        }