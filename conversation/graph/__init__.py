"""graph：静态拓扑、边信息修改、speech 传播与会话私有子图。

边增删只归 edges，权限/可见性/受众修改只归 routing，提交后传递只归 propagation；
单角色默认不启用路由与传播，节点不持有拓扑或调度状态。
"""

from .edges import Edge, EdgeSet
from .propagation import SpeechPropagation
from .routing import ChannelRouting, parse_permission
from .subgraph import GraphScope
from .topology import GraphTopology

__all__ = [
    "ChannelRouting",
    "Edge",
    "EdgeSet",
    "GraphScope",
    "GraphTopology",
    "SpeechPropagation",
    "parse_permission",
]
