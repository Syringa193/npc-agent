"""角色 agent 子域：固定回合执行骨架与可替换的模型解析、结果路由。

RoleAgent 负责上下文、provider、工具循环与产物准备；提交历史和交付输出仍由
外层 Turn 控制，默认 parser/router 只是可替换的能力实现。
"""

from .response_parse import DefaultResponseParse
from .result_router import DefaultResultRouter
from .role_agent import RoleAgent

__all__ = [
    "DefaultResponseParse",
    "DefaultResultRouter",
    "RoleAgent",
]
