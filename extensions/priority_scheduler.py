"""参考扩展：把调度顺序换成固定优先级。默认核心是 FIFO。"""

from npc_agent.conversation.plugins.reference.priority import install_priority_ordering


def setup(api) -> None:
    install_priority_ordering(api)
