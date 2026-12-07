"""runtime：对话层执行机制（门面、节点外壳、回合执行、输出、视图）。

本包拥有门面、准入账本、Turn、输出和只读投影；默认激活策略在
`conversation/activation/`，Graph 与 Scheduler 由 runtime 私有持有并通过门面方法
管理；适配器与插件不得 import 本实现包，纯类型标注除外。
"""

from .runtime import SingleRuntime
from .usage import UsagePricer

__all__ = ["SingleRuntime", "UsagePricer"]
