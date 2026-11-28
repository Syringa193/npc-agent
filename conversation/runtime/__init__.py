"""runtime：对话层执行机制（门面、节点外壳、回合执行、输出、视图）。

本包拥有门面、准入账本、Turn、输出和只读投影；activation 虽为默认策略，仍通过
PluginAPI 注册。适配器与插件不得 import 本实现包，纯类型标注除外。
"""

from .runtime import SingleRuntime

__all__ = ["SingleRuntime"]
