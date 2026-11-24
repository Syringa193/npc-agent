"""runtime：对话层执行机制（门面、节点外壳、回合执行、输出、视图）。

合同模块在 conversation 根（types/actions/turn_events/events/hook_bus）；
本包是运行时实现，适配器与插件不可 import（TYPE_CHECKING 纯类型标注除外）。
"""

from .runtime import ConversationRuntime

__all__ = ["ConversationRuntime"]
