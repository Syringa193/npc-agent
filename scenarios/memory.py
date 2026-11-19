"""上下文扩展场景：E 历史只追加 + 窗口裁剪 / F contributor 注入外部知识。

记忆/压缩不内置：长对话历史只追加，上下文窗口负责裁剪；角色“知道什么”由
游戏经 contributor 提供。全离线。
"""

import tempfile

from npc_agent.conversation.role.types import ContextContributor
from npc_agent.inbound import direct_event
from npc_agent.shared.context_block import StabilityTier
from npc_agent.shared.llm_messages import LLMRequest, LLMResponse, Message
from npc_agent.shared.turn import ContextBuilt

from .harness import build


class AlwaysSpeak:
    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        return LLMResponse(text='{"say": "话%d", "actions": []}' % self.calls)


class ExternalKnowledge:
    """开发者自定义 contributor：把游戏侧知识注入上下文（核心零改动）。"""

    source = "external_knowledge"
    tier = StabilityTier.VOLATILE

    def __init__(self, fact: str) -> None:
        self._fact = fact

    def render(self, role, intent, game_view) -> list[Message]:
        return [Message("system", f"[外部知识]\n{self._fact}")]


async def long_dialogue() -> dict:
    """E：30 轮长对话历史只追加（不自动压缩），上下文按窗口裁剪。"""
    with tempfile.TemporaryDirectory() as d:
        h = await build(AlwaysSpeak(), save_dir=d)
        role = h.roles.get("blacksmith")
        builds: list[ContextBuilt] = []
        h.events.on_event(ContextBuilt, builds.append)
        for i in range(30):
            await h.pipeline.submit(direct_event("blacksmith", f"第{i}句"))
        assert len(role.history) == 60, len(role.history)  # 30 问 + 30 答，无压缩
        window = role.profile.context.history_window
        history_blocks = [
            b for b in builds[-1].blocks if b.source == "history"
        ]
        rendered = sum(len(b.messages) for b in history_blocks)
        assert rendered <= window, (rendered, window)
        return {
            "rounds": 30,
            "history_len": len(role.history),
            "context_history_rendered": rendered,
            "window": window,
            "note": "历史只追加，压缩留给插件；上下文按窗口裁剪",
        }


async def knowledge_contributor() -> dict:
    """F：注册自定义 contributor 注入知识，无需改核心。"""
    with tempfile.TemporaryDirectory() as d:
        h = await build(AlwaysSpeak(), save_dir=d)
        role_api = h.pipeline.make_role_hooks_api()
        role_api.register_contributor(ExternalKnowledge("汤姆其实去了村北"))
        builds: list[ContextBuilt] = []
        h.events.on_event(ContextBuilt, builds.append)
        await h.pipeline.submit(direct_event("blacksmith", "你知道汤姆在哪吗？"))
        sources = {b.source for b in builds[-1].blocks}
        assert "external_knowledge" in sources, sources
        return {
            "context_sources": sorted(sources),
            "note": "知识由 contributor 注入，核心不内置记忆",
        }


async def run() -> dict:
    return {
        "E_long_dialogue": await long_dialogue(),
        "F_knowledge_contributor": await knowledge_contributor(),
    }