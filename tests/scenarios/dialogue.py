"""场景 1：单角色对话 + 工具循环 + 存档恢复。"""

import tempfile

from conversation.role.provider.mock import MockProvider
from inbound import direct_event
from conversation.turn_events import ToolCompleted

from tests.support.harness import build


async def run() -> dict:
    """运行对话、工具循环与存档恢复场景。"""
    with tempfile.TemporaryDirectory() as d:
        h = await build(MockProvider(), save_dir=d)
        tools = []
        h.events.on_event(ToolCompleted, tools.append)

        result = await h.pipeline.submit(direct_event("blacksmith", {"text": "看看周围"}))
        assert result is not None
        assert result.response.say
        assert tools and tools[0].call.name == "look"

        # 重启：同一存档目录重新装配
        h2 = await build(MockProvider(), save_dir=d)
        view = h2.pipeline.get_role_view("blacksmith")
        history = h2.pipeline.get_role_history("blacksmith")
        assert view.turn_count == 1
        assert history[-1].kind == "dialogue"
        assert history[-1].source_id == "blacksmith"

        return {
            "transcript": [
                ("player", "看看周围"),
                ("blacksmith", result.response.say),
            ],
            "tool": tools[0].call.name,
            "persisted_turns": view.turn_count,
        }
