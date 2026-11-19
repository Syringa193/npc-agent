"""静态关系图：只描述谁在场、谁能把消息传给谁。

Topology 不持有激活状态、inbox、phase、epoch，也不执行投递或插件。
Runtime 读这张图，自己决定何时、向谁投递；节点状态在 runtime 内。
"""

from __future__ import annotations

from npc_agent.conversation.graph.edges import Edge, EdgeSet


class GraphTopology:
    def __init__(
        self,
        *,
        edges: EdgeSet | None = None,
        members: set[str] | None = None,
    ) -> None:
        self.edges = edges or EdgeSet()
        self._members: set[str] = set(members or ())

    # -- 成员 ------------------------------------------------------------
    def add_member(self, role_id: str) -> None:
        self._members.add(role_id)

    def remove_member(self, role_id: str) -> None:
        self._members.discard(role_id)

    def has_member(self, role_id: str) -> bool:
        return role_id in self._members

    def members(self) -> tuple[str, ...]:
        return tuple(sorted(self._members))

    # -- 边 --------------------------------------------------------------
    def add_edge(self, source_id: str, target_id: str) -> None:
        self.edges.add_edge(Edge(source_id, target_id))

    def remove_edge(self, source_id: str, target_id: str) -> bool:
        return self.edges.remove_edge(source_id, target_id)

    def edge(self, source_id: str, target_id: str) -> Edge | None:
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
        return {
            "members": list(self.members()),
            "edges": self.edges.snapshot(),
        }
