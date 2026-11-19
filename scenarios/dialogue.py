"""场景 1：单角色对话 + 工具循环 + 存档恢复。"""

import tempfile

from npc_agent.conversation.role.provider.mock import MockProvider
from npc_agent.inbound import direct_event
from npc_agent.shared.turn import ToolCompleted

from .harness import build


async def run() -> dict:
    with tempfile.TemporaryDirectory() as d:
        h = await build(MockProvider(), save_dir=d)
        tools = []
        h.events.on_event(ToolCompleted, tools.append)

        result = await h.pipeline.submit(direct_event("blacksmith", "看看周围"))
        assert result is not None
        assert result.response.say
        assert tools and tools[0].call.name == "look"

        # 重启：同一存档目录重新装配
        h2 = await build(MockProvider(), save_dir=d)
        restored = h2.roles.get("blacksmith")
        assert restored.turn_count == 1
        assert restored.history[-1].role == "assistant"

        return {
            "transcript": [
                ("player", "看看周围"),
                ("blacksmith", result.response.say),
            ],
            "tool": tools[0].call.name,
            "persisted_turns": restored.turn_count,
        }
