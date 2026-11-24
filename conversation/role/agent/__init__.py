"""角色 Agent 子域：回合执行器与模型/工具循环。

role_agent.py 负责一个角色回合的组装与执行；agent_loop.py 负责单次/多轮
模型请求、解析、工具调用与降级。策略与产物 DTO 在 role/types.py。
"""

from conversation.role.types import AgentTurnOutcome, ToolPolicy

from .agent_loop import AgentLoopResult, run_agent_loop
from .role_agent import RoleAgent

__all__ = [
    "AgentLoopResult",
    "AgentTurnOutcome",
    "RoleAgent",
    "ToolPolicy",
    "run_agent_loop",
]
