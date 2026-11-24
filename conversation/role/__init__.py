"""角色模型：内容卡、运行时档案与视图（静态信息 + 对话历史）。"""

from .manager import RoleManager
from .profile import RoleProfile
from .role import Role
from .types import ContextPolicy, RoleCard, RoleView, ToolPolicy

__all__ = [
    "ContextPolicy",
    "Role",
    "RoleCard",
    "RoleManager",
    "RoleProfile",
    "RoleView",
    "ToolPolicy",
]
