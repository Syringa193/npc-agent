"""角色域公开入口：状态模型、角色管理器、运行期服务与更新注册表。

Role 只拥有卡、历史与写入不变量；可替换能力由 RoleServices 组合。外部运行时
通过 RoleManager 访问角色，不直接获取活 Role 或原始存档。
"""

from .manager import RoleManager
from .role import Role
from .services import RoleServices
from .types import (
    ContextPolicy,
    RoleCard,
    RolePatch,
    RoleUpdate,
    RoleUpdateRegistry,
    RoleView,
    ToolPolicy,
    default_role_update_registry,
)

__all__ = [
    "ContextPolicy",
    "Role",
    "RoleCard",
    "RoleManager",
    "RolePatch",
    "RoleServices",
    "RoleUpdate",
    "RoleUpdateRegistry",
    "RoleView",
    "ToolPolicy",
    "default_role_update_registry",
]
