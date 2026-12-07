"""主动发起场景：目标来自角色卡 → 场景激活策略 → 角色自主发起。全离线。

机会规划不内置：目标由游戏/插件作为普通感知交给角色，场景自行注册人格自检
策略；框架只保留输入三态、固定 activate/strength 结论与开放 payload。
"""

import tempfile

from conversation.role.types import LLMRequest, LLMResponse
from conversation.types import Activation, ActivationContext, ActivationDecision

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


class PersonaJudge:
    """场景自带的离线人格判断器。"""

    def __init__(self, allowed: bool) -> None:
        """保存这次判断的结果。"""
        self.allowed = allowed

    async def yes_no(
        self, question: str, *, context: str = "", default: bool = False
    ) -> bool:
        """返回预设的是/否结果；本场景不需要模型调用。"""
        return self.allowed


def install_persona_gate(harness, judge: PersonaJudge) -> None:
    """为主动发起安装场景专用人格自检策略。"""

    async def gate(context: ActivationContext) -> ActivationDecision:
        """按目标文本询问是否符合人格；失败默认不发。"""
        goal = str(context.trigger.data.get("goal", ""))
        allowed = await judge.yes_no(
            "以这个角色的身份主动发起这个对话合适吗？",
            context=goal,
            default=False,
        )
        if allowed:
            return ActivationDecision(True, reason="persona_allowed")
        return ActivationDecision(False, reason="persona_rejected")

    harness.stack.api.register_activation_policy(gate)


async def run() -> dict:
    """运行人格自检放行与拒绝两条主动发起路径。"""
    with tempfile.TemporaryDirectory() as d:
        # 人格自检放行
        h = await build(SpeakProvider(), save_dir=d)
        install_persona_gate(h, PersonaJudge(True))
        view = h.pipeline.get_role_view("blacksmith")
        goal = view.card.goals[0]  # 静态目标来自角色卡

        result = await h.pipeline.perceive_role(
            "blacksmith",
            {"goal": goal},
            source_id="game",
            activation=Activation.AUTO,
        )
        assert result is not None and result.spoke

        # 人格自检否决则不发
        h2 = await build(SpeakProvider(), save_dir=d)
        install_persona_gate(h2, PersonaJudge(False))
        blocked = await h2.pipeline.perceive_role(
            "blacksmith",
            {"goal": "不合时宜的话"},
            source_id="game",
            activation=Activation.AUTO,
        )
        assert blocked is None

        return {
            "goal": goal,
            "spoke": result.response.say,
            "persona_blocked": blocked is None,
            "note": "主动发起由场景策略判断；目标由角色卡/插件提供",
        }
