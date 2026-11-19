"""主动发起场景：目标来自角色卡 → 人格自检闸门 → 主动发起。全离线。

机会规划不内置：目标由游戏/插件提供，核心只暴露 initiate 入口与 initiate_gate
扩展点。本场景用参考判断器插件做人格自检。
"""

import tempfile

from npc_agent.conversation.plugins.reference.decision import Decision, ScriptedDecisionProvider
from npc_agent.shared.llm_messages import LLMRequest, LLMResponse

from .harness import build


class SpeakProvider:
    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        return LLMResponse(text='{"say": "我得去找汤姆", "actions": []}')


async def run() -> dict:
    with tempfile.TemporaryDirectory() as d:
        # 人格自检放行
        judge = ScriptedDecisionProvider([Decision(True, 0.9, "符合人格")])
        h = await build(SpeakProvider(), save_dir=d, decision_provider=judge)
        role = h.roles.get("blacksmith")
        goal = role.card.goals[0]  # 静态目标来自角色卡

        result = await h.pipeline.initiate("blacksmith", goal)
        assert result is not None and result.spoke
        assert result.intent.kind == "initiate"

        # 人格自检否决则不发
        h2 = await build(
            SpeakProvider(),
            save_dir=d,
            decision_provider=ScriptedDecisionProvider([Decision(False, 0.1)]),
        )
        blocked = await h2.pipeline.initiate("blacksmith", "不合时宜的话")
        assert blocked is None

        return {
            "goal": goal,
            "spoke": result.response.say,
            "persona_blocked": blocked is None,
            "note": "主动发起经人格自检闸门；目标由角色卡/插件提供",
        }