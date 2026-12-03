"""角色 agent 子域：固定回合执行骨架、可选流式调用与工具实现。

RoleAgent 负责上下文、provider、工具循环与产物准备；StreamingCompletion 只在可选
流式路径中消费增量并投影台词；提交历史和交付输出仍由外层 Turn 控制。模型格式
与结果路由接口在 conversation/role/protocols.py，默认 parser/router 由
conversation 层装配。
"""

from .role_agent import RoleAgent
from .tools import ToolRegistry

__all__ = ["RoleAgent", "ToolRegistry"]
