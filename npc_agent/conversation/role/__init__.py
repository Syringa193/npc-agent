"""角色模型：内容卡、运行时档案与视图（静态信息 + 对话历史）。"""

from .card import RoleCard
from .manager import RoleManager
from .policies import ContextPolicy, ToolPolicy
from .profile import RoleProfile
from .role import Role
from .view import RoleView

__all__ = [
    "ContextPolicy",
    "Role",
    "RoleCard",
    "RoleManager",
    "RoleProfile",
    "RoleView",
    "ToolPolicy",
]