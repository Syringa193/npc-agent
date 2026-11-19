"""场景 2：村庄广播扇入 + 话语传播 + 共享 lane 串行。全离线。"""

import tempfile

from npc_agent.inbound import (
    BroadcastAdapter,
    EngineEvent,
    direct_event,
    group_resolver,
)
from npc_agent.shared.inputs import EventKind
from npc_agent.shared.llm_messages import LLMRequest, LLMResponse
from npc_agent.shared.turn import TurnCompleted

from .harness import build


class VillageProvider:
    """按顺序给台词；环境事件回应一句，之后沉默收口。"""

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        if self.calls <= 2:
            return LLMResponse(
                text='{"say": "我去广场看看。", "actions": [{"type": "emote", "name": "alert"}]}',
                model="scenario",
            )
        return LLMResponse(text='{"say": null, "actions": []}', model="scenario")


async def run() -> dict:
    with tempfile.TemporaryDirectory() as d:
        provider = VillageProvider()

        def edit(channels):
            channels.add("elder", "blacksmith", can_activate=True)

        h = await build(provider, save_dir=d, graph_edit=edit)
        spoken: list[str] = []

        async def record(event: TurnCompleted) -> None:
            if event.result.spoke:
                spoken.append(event.role_id)

        h.events.on_event(TurnCompleted, record)
        # 同一外部时刻广播给两个角色：用参考广播适配器展开（游戏决定收件人）
        adapter = BroadcastAdapter(
            group_resolver({"square": ["blacksmith", "elder"]})
        )
        alarm = EngineEvent(
            kind=EventKind.WORLD_CHANGE,
            source_id="world",
            text="广场上有人大喊：有贼！",
            audience="square",
            salience=0.9,
        )
        results = await h.pipeline.submit_batch(adapter.adapt(alarm))
        assert any(result is not None for result in results)
        assert "blacksmith" in spoken and "elder" in spoken, spoken

        # 同一 lane 串行：把两个角色放进 village lane，观察票号推进
        h.pipeline.runtime.scheduler.set_lane("blacksmith", "village")
        h.pipeline.runtime.scheduler.set_lane("elder", "village")
        await h.pipeline.submit(direct_event("elder", "大家都在吗？"))

        return {
            "speakers": spoken,
            "lane": h.pipeline.runtime.scheduler.lane_of("blacksmith"),
            "lane_state": h.pipeline.runtime.scheduler.snapshot()["lanes"].get("village"),
            "note": "广播扇入并行响应；同 lane 串行",
        }