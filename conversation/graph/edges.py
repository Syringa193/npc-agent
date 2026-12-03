"""边集：拓扑里的纯关系与方向策略。

边表示 source 可以把消息传给 target；target_id 可以是 "*"。方向策略与可选
transform 只描述这条有向边如何处理经过的信息；权限/可见性/激活语义由
graph/routing.py 解释，边本身不执行投递。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Edge:
    """一条有向消息通道，携带本方向的策略与可选 transform。"""

    source_id: str
    target_id: str
    policy: dict[str, Any] = field(default_factory=dict)
    transform: Callable[[Any], Any] | None = None

    def snapshot(self) -> dict:
        """返回边的可观测快照。"""
        return {"source": self.source_id, "target": self.target_id}


@dataclass
class EdgeSet:
    """边集：负责带方向策略的边增删与查询；不持有时间或角色状态。"""

    _edges: dict[tuple[str, str], Edge] = field(default_factory=dict)

    def add_edge(self, edge: Edge) -> None:
        """添加或覆盖一条边。"""
        self._edges[(edge.source_id, edge.target_id)] = edge

    def remove_edge(self, source_id: str, target_id: str) -> bool:
        """删除一条边；存在则删除并返回 True。"""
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

    def all(self) -> list[Edge]:
        """返回全部边；用于权限同步与观测。"""
        return list(self._edges.values())

    def snapshot(self) -> list[dict]:
        """按源/目标排序返回全部边快照。"""
        return [
            edge.snapshot()
            for edge in sorted(
                self._edges.values(), key=lambda e: (e.source_id, e.target_id)
            )
        ]
