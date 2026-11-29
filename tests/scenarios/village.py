"""场景 2：村庄广播扇入 + 话语传播 + 并行执行。全离线。"""

import tempfile

from inbound import (
    BroadcastAdapter,
    EngineEvent,
    direct_event,
    group_resolver,
)
from conversation.role.types import LLMRequest, LLMResponse
from conversation.types import Activation
from conversation.turn_events import TurnCompleted

from tests.support.harness import build


class VillageProvider:
    """按顺序给台词；环境事件回应一句，之后沉默收口。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """前两次返回带表情的动作台词，之后沉默。"""
        self.calls += 1
        if self.calls <= 2:
            return LLMResponse(
                text='{"version": 1, "say": "我去广场看看。", "actions": [{"type": "emote", "name": "alert"}]}',
                model="scenario",
            )
        return LLMResponse(text='{"version": 1, "say": null, "actions": []}', model="scenario")


async def run() -> dict:
    """运行广播扇入、话语传播与并行执行场景。"""
    with tempfile.TemporaryDirectory() as d:
        provider = VillageProvider()

        def edit(channels):
            """建立 elder 到 blacksmith 的激活通道。"""
            channels.add("elder", "blacksmith", can_activate=True)

        h = await build(provider, save_dir=d, graph_edit=edit)
        spoken: list[str] = []

        async def record(event: TurnCompleted) -> None:
            """记录实际发言的角色。"""
            if event.result.spoke:
                spoken.append(event.role_id)

        h.events.on_event(TurnCompleted, record)
        # 同一外部时刻广播给两个角色：用默认广播适配器展开（游戏决定收件人）
        adapter = BroadcastAdapter(
            group_resolver({"square": ["blacksmith", "elder"]})
        )
        alarm = EngineEvent(
            source_id="world",
            audience="square",
            payload={"text": "广场上有人大喊：有贼！", "salience": 0.9},
            activation=Activation.AUTO,
        )
        results = await h.pipeline.submit_batch(adapter.adapt(alarm))
        assert any(result is not None for result in results)
        assert "blacksmith" in spoken and "elder" in spoken, spoken

        # 单 FIFO + N 匿名槽：广播扇入的回合并行执行，先完成先输出。
        await h.pipeline.wait_idle()
        await h.pipeline.submit(direct_event("elder", {"text": "大家都在吗？"}))
        scheduler = h.pipeline.snapshot()["scheduler"]

        return {
            "speakers": spoken,
            "scheduler": scheduler,
            "note": "广播扇入并行响应；单 FIFO + N 匿名执行槽",
        }
