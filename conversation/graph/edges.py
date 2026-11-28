"""边集：拓扑里的纯关系。

边只表示 source 可以把消息传给 target；target_id 可以是 "*"。
边的增删由 EdgeSet 负责；权限、可见性、激活语义、改写与丢弃全部由
graph/routing.py 的路由层处理，边本身不携带任何语义。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Edge:
    """一条纯消息通道；target_id 可以是 "*" 表示任意目标。"""

    source_id: str
    target_id: str

    def snapshot(self) -> dict:
        """返回边的可观测快照。"""
        return {"source": self.source_id, "target": self.target_id}


@dataclass
class EdgeSet:
    """边集：负责边增删与查询；不持有时间、权限或角色状态。"""

    _edges: dict[tuple[str, str], Edge] = field(default_factory=dict)

    def add_edge(self, edge: Edge) -> None:
        """添加或覆盖一条边。"""
        self._edges[(edge.source_id, edge.target_id)] = edge

    def remove_edge(self, source_id: str, target_id: str) -> bool:
        """输入层/剧本时间轴收权：删掉一条边。存在则删除并返回 True。"""
        return self._edges.pop((source_id, target_id), None) is not None

    def edge(self, source_id: str, target_id: str) -> Edge | None:
        """按源/目标取边；精确边优先于该源的通配边。"""
        edge = self._edges.get((source_id, target_id))
        if edge is not None:
            return edge
        return self._edges.get((source_id, "*"))

    def edges_from(self, source_id: str) -> list[Edge]:
        """返回某个源的全部出边（含通配边）。"""
        return [e for (s, _), e in self._edges.items() if s == source_id]

    def snapshot(self) -> list[dict]:
        """按源/目标排序返回全部边快照。"""
        return [
            edge.snapshot()
            for edge in sorted(
                self._edges.values(), key=lambda e: (e.source_id, e.target_id)
            )
        ]
