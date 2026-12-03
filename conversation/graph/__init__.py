"""graph：全局拓扑、有向边策略、路由、speech 传播与会话私有子图。

对外只有一个统一门面 Graph；GraphScope 只服务于 meeting，表示会议期间的全连接图。
Graph 决定能否发送、沿哪些边发送以及每条边的修改，Pipeline 不直接接触实现类。
"""

from .graph import Graph
from .subgraph import GraphScope

__all__ = ["Graph", "GraphScope"]
