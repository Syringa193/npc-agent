"""接口层：输入/输出与对话层之间的边界契约与钩子（第一层，Pipeline 管）。"""

from .api import InterfaceAPI
from .boundary import BoundaryHooks
from .types import ActionContext

__all__ = ["ActionContext", "BoundaryHooks", "InterfaceAPI"]
