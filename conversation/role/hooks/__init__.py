"""角色内部钩子入口：只介入上下文、模型、解析与工具相位。

这里不接触节点准入、图边或调度；角色级钩子通过 parent 链叠加全局默认。
"""

from .api import RoleHookAPI
from .role_hooks import RoleHooks

__all__ = ["RoleHookAPI", "RoleHooks"]
