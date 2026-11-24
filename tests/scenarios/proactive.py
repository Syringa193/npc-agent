"""主动发起场景：目标来自角色卡 → 人格自检闸门 → 主动发起。全离线。

机会规划不内置：目标由游戏/插件提供，核心只暴露 initiate_role 入口与主动发起
闸门扩展点。本场景用默认判断器插件做人格自检。
"""

import tempfile

from conversation.plugins.defaults.decision import Decision, ScriptedDecisionProvider
from conversation.types import LLMRequest, LLMResponse

from tests.support.harness import build


class SpeakProvider:
    """固定返回一句主动台词的离线 provider。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回主动发起台词。"""
        self.calls += 1
        return LLMResponse(text='{"say": "我得去找汤姆", "actions": []}')


async def run() -> dict:
    """运行人格自检放行与拒绝两条主动发起路径。"""
    with tempfile.TemporaryDirectory() as d:
        # 人格自检放行
        judge = ScriptedDecisionProvider([Decision(True, 0.9, "符合人格")])
        h = await build(SpeakProvider(), save_dir=d, decision_provider=judge)
        view = h.pipeline.get_role_view("blacksmith")
        goal = view.card.goals[0]  # 静态目标来自角色卡

        result = await h.pipeline.initiate_role("blacksmith", goal)
        assert result is not None and result.spoke
        assert result.intent_kind == "initiate"

        # 人格自检否决则不发
        h2 = await build(
            SpeakProvider(),
            save_dir=d,
            decision_provider=ScriptedDecisionProvider([Decision(False, 0.1)]),
        )
        blocked = await h2.pipeline.initiate_role("blacksmith", "不合时宜的话")
        assert blocked is None

        return {
            "goal": goal,
            "spoke": result.response.say,
            "persona_blocked": blocked is None,
            "note": "主动发起经人格自检闸门；目标由角色卡/插件提供",
        }
