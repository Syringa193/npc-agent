"""静态关系图：只描述谁在场、谁能把消息传给谁。

Topology 不持有激活状态、inbox、phase、epoch，也不执行投递或插件。
Runtime 读这张图，自己决定何时、向谁投递；节点状态在 runtime 内。
"""

from __future__ import annotations

from conversation.graph.edges import Edge, EdgeSet


class GraphTopology:
    """静态成员集合与消息边；不持有任何运行时状态。"""

    def __init__(
        self,
        *,
        edges: EdgeSet | None = None,
        members: set[str] | None = None,
    ) -> None:
        """用可选初始边与成员创建拓扑。"""
        self.edges = edges or EdgeSet()
        self._members: set[str] = set(members or ())

    # -- 成员 ------------------------------------------------------------
    def add_member(self, role_id: str) -> None:
        """登记一个在场角色。"""
        self._members.add(role_id)

    def remove_member(self, role_id: str) -> None:
        """移除一个在场角色。"""
        self._members.discard(role_id)

    def has_member(self, role_id: str) -> bool:
        """判断角色是否在场。"""
        return role_id in self._members

    def members(self) -> tuple[str, ...]:
        """返回排序后的在场角色 id。"""
        return tuple(sorted(self._members))

    # -- 边 --------------------------------------------------------------
    def add_edge(self, source_id: str, target_id: str) -> None:
        """添加一条消息边。"""
        self.edges.add_edge(Edge(source_id, target_id))

    def remove_edge(self, source_id: str, target_id: str) -> bool:
        """删除一条消息边，返回是否存在。"""
        return self.edges.remove_edge(source_id, target_id)

    def edge(self, source_id: str, target_id: str) -> Edge | None:
        """按源/目标取边，精确边优先于通配边。"""
        return self.edges.edge(source_id, target_id)

    def out_edges(self, source_id: str) -> list[Edge]:
        """展开通配边；调用方仍需自行跳过 source 与不存在的成员。"""
        expanded: list[Edge] = []
        for edge in self.edges.edges_from(source_id):
            if edge.target_id != "*":
                expanded.append(edge)
                continue
            expanded.extend(
                Edge(source_id, target)
                for target in self._members
                if target != source_id
            )
        return expanded

    def snapshot(self) -> dict:
        """返回成员与边的可观测快照。"""
        return {
            "members": list(self.members()),
            "edges": self.edges.snapshot(),
        }
