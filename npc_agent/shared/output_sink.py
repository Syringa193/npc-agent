"""输出汇点协议：对话层交给游戏的唯一出口。

OutputSink 由输出层实现，把中性响应转成游戏能懂的动作。对话层只依赖这个
协议，不依赖具体输出实现。输出即时交付（先完成先输出）；交付后不可撤回，
失败只能补偿（观测见 OutputDispatchFailed 事件）。
"""

from typing import Protocol

from npc_agent.shared.actions import Action
from npc_agent.shared.response import RoleResponse


class OutputSink(Protocol):
    """对话层唯一的外部输出通道；输出层负责实现。"""

    async def dispatch(
        self, role_id: str, response: RoleResponse, turn_id: str = ""
    ) -> list[Action]:
        """把中性响应交给游戏，返回真正执行的动作。"""
        ...