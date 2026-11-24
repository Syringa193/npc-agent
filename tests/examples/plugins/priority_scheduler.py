"""示例扩展：把调度顺序换成固定优先级。默认核心是 FIFO。"""

from conversation.plugins.defaults.priority import install_priority_ordering


def setup(api) -> None:
    """把调度规则替换为固定优先级。"""
    install_priority_ordering(api)
