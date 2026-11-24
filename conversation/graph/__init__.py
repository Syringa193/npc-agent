"""graph：静态关系图。

- topology：角色成员、边、邻接查询（无时间/状态/插件）；
- edges：Edge / EdgeSet。

核心没有图消息层：节点间交流是插件（propagation）经 effect 投递实现的。
角色运行时的动态状态在 conversation/runtime/role_runtime.py；投递、插件、传播都在 conversation 层。
"""

from .edges import Edge, EdgeSet
from .topology import GraphTopology

__all__ = [
    "Edge",
    "EdgeSet",
    "GraphTopology",
]
