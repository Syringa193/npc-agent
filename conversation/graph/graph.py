"""Graph：全局拓扑、通道路由与 speech 传播的统一门面。

Runtime 持有本对象并调用它的传播接口；Graph 决定能否发送、沿哪些有向边
发送以及每条边的修改。实际投递只使用 runtime 提供的 delivery port，因此
PluginHost 的后台任务跟踪和 wait_idle 仍然有效。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from conversation.turn_events import EdgeChanged, TurnCompleted
from conversation.types import (
    Effect,
    EventStream,
    parse_permission,
)

from .edges import Edge, EdgeSet
from .propagation import SpeechPropagation
from .routing import ChannelRouting
from .topology import GraphTopology


class Graph:
    """全局图门面：拓扑、方向策略、路由与传播的唯一管理入口。"""

    def __init__(self, events: EventStream) -> None:
        """创建空拓扑，路由与传播由 install 显式启用。"""
        self._events = events
        self._edges = EdgeSet()
        self._topology = GraphTopology(edges=self._edges)
        self._routing: ChannelRouting | None = None
        self._propagation: SpeechPropagation | None = None
        self._api: Any = None

    # -- 成员与边 --------------------------------------------------------
    def add_member(self, role_id: str) -> None:
        """登记一个在场角色。"""
        self._topology.add_member(role_id)

    def remove_member(self, role_id: str) -> None:
        """移除一个角色及其拓扑关系。"""
        self._topology.remove_member(role_id)

    def members(self) -> tuple[str, ...]:
        """返回排序后的在场角色。"""
        return self._topology.members()

    def edge(self, source_id: str, target_id: str) -> Edge | None:
        """按源/目标读取一条边，包含该方向策略。"""
        return self._topology.edge(source_id, target_id)

    def out_edges(self, source_id: str) -> list[Edge]:
        """返回展开后的出边，并用精确权限覆盖通配边的目标策略。"""
        edges = self._topology.out_edges(source_id)
        if self._routing is None:
            return edges
        permissions = self._routing.permissions
        resolved: list[Edge] = []
        for edge in edges:
            policy = permissions.get((source_id, edge.target_id))
            if policy is not None:
                edge = Edge(
                    edge.source_id,
                    edge.target_id,
                    policy=policy,
                    transform=edge.transform,
                )
            resolved.append(edge)
        return resolved

    async def update_edge(
        self,
        source_id: str,
        target_id: str,
        config: dict | None = None,
        reason: str = "",
    ) -> None:
        """增删一条纯通道边并发布 EdgeChanged；config 包含本方向策略。"""
        if config is None:
            self._edges.remove_edge(source_id, target_id)
        else:
            raw = config if isinstance(config, dict) else {}
            transform = raw.get("transform")
            if transform is not None and not callable(transform):
                raise TypeError("Edge.transform 必须是可调用对象")
            self._edges.add_edge(
                Edge(
                    source_id,
                    target_id,
                    policy=parse_permission(raw),
                    transform=transform,
                )
            )
        await self._events.emit(
            EdgeChanged(source_id, target_id, config, reason)
        )

    # -- 安装与投递 ------------------------------------------------------
    def install(
        self,
        api: Any,
        *,
        permissions: dict[tuple[str, str], dict] | None = None,
        audience: bool = True,
        enforce_permissions: bool = False,
        propagation: bool = True,
    ) -> None:
        """安装通道路由与传播能力；delivery port 由 runtime 注入。"""
        if self._routing is not None or self._propagation is not None:
            raise RuntimeError("Graph 已经安装")
        self._api = api
        if permissions is not None:
            self._normalize_permissions(permissions)
        if audience or enforce_permissions or propagation:
            routing = ChannelRouting(
                permissions=permissions,
                audience=audience,
                enforce_permissions=enforce_permissions,
            )
            if audience or enforce_permissions:
                routing.install(api)
            self._routing = routing
            if permissions is not None or enforce_permissions:
                self._sync_edge_policies()
        if propagation:
            self._propagation = SpeechPropagation()
            self._propagation.bind(
                getattr(api, "deliver_effect_later", None),
                getattr(api, "spawn", None),
            )
            api.register_effect(
                "speech", SpeechPropagation.receive_speech, "节点间话语"
            )

    def enable_permissions(
        self, permissions: dict[tuple[str, str], dict] | None = None
    ) -> None:
        """在已安装的路由层上开启或替换通道权限。"""
        if self._routing is None:
            raise RuntimeError("Graph 未安装 routing")
        if permissions is not None:
            self._normalize_permissions(permissions)
            current = self._routing.permissions
            if current is not permissions:
                current.clear()
                current.update(permissions)
        self._routing.enable_permissions(None)
        if self._api is not None and not self._routing.installed:
            self._routing.install(self._api)
        self._sync_edge_policies()

    @staticmethod
    def _normalize_permissions(
        permissions: dict[tuple[str, str], dict]
    ) -> None:
        """把装配方提供的权限表原地规范化为路由/守卫共用形状。"""
        for key, value in list(permissions.items()):
            permissions[key] = parse_permission(value)

    def _sync_edge_policies(self) -> None:
        """把路由权限表同步回每条边的方向策略。"""
        if self._routing is None:
            return
        permissions = self._routing.permissions
        for edge in self._edges.all():
            policy = permissions.get((edge.source_id, edge.target_id))
            if policy is None and edge.target_id != "*":
                policy = permissions.get((edge.source_id, "*"))
            self._edges.add_edge(
                Edge(
                    edge.source_id,
                    edge.target_id,
                    policy=policy or {},
                    transform=edge.transform,
                )
            )

    def _sync_edge_permission(self, source_id: str, target_id: str) -> None:
        """把单条权限变化同步到命中的方向边。"""
        if self._routing is None:
            return
        edge = self._edges.edge(source_id, target_id)
        if edge is None:
            return
        permissions = self._routing.permissions
        if edge.target_id == target_id:
            policy = permissions.get((source_id, target_id))
            if policy is None and edge.target_id != "*":
                policy = permissions.get((source_id, "*"))
        else:
            policy = permissions.get((source_id, "*"))
        self._edges.add_edge(
            Edge(
                source_id,
                edge.target_id,
                policy=policy or {},
                transform=edge.transform,
            )
        )

    # -- 传播执行 --------------------------------------------------------
    def transmit_turn(self, event: TurnCompleted) -> None:
        """把已提交回合交给 propagation 做批量分发。"""
        if self._propagation is None:
            return
        self._propagation.transmit_turn(
            event, self.out_edges(event.role_id), self._routing
        )

    def transmit(self, effect: Effect) -> bool:
        """沿 source→target 的有向边分发一条显式 effect。"""
        if self._propagation is None:
            return False
        if not self._topology.has_member(effect.target_id):
            return False
        edge = self._topology.edge(effect.source_id, effect.target_id)
        if edge is None:
            return False
        if self._routing is not None:
            policy = self._routing.permissions.get(
                (effect.source_id, effect.target_id)
            )
            if policy is not None:
                edge = Edge(
                    effect.source_id,
                    effect.target_id,
                    policy=policy,
                    transform=edge.transform,
                )
        return self._propagation.transmit(edge, effect, self._routing)

    def finish_turn(self, turn_id: str) -> None:
        """传播任务落地后清理该回合的定向受众。"""
        if self._propagation is not None:
            self._propagation.finish_turn(turn_id, self._routing)
        elif self._routing is not None:
            self._routing.clear(turn_id)

    # -- 定向受众与权限 --------------------------------------------------
    def direct(self, turn_id: str, targets: Iterable[str]) -> None:
        """标记一个回合的定向受众。"""
        if self._routing is None:
            raise RuntimeError("Graph 未安装 routing")
        self._routing.direct(turn_id, targets)

    def clear_direct(self, turn_id: str) -> None:
        """清除一个回合的定向受众。"""
        if self._routing is None:
            return
        self._routing.clear(turn_id)

    def set_permission(
        self, source_id: str, target_id: str, data: dict | None
    ) -> None:
        """设置一条通道权限，并同步到对应方向边策略。"""
        if self._routing is None:
            raise RuntimeError("Graph 未安装 routing")
        self._routing.set_permission(source_id, target_id, data)
        self._sync_edge_permission(source_id, target_id)

    def remove_permission(self, source_id: str, target_id: str) -> None:
        """删除一条通道权限，并把对应边策略恢复为默认拒绝。"""
        if self._routing is None:
            raise RuntimeError("Graph 未安装 routing")
        self._routing.remove_permission(source_id, target_id)
        self._sync_edge_permission(source_id, target_id)

    # -- 观测 ------------------------------------------------------------
    def topology_snapshot(self) -> dict:
        """返回成员与边的只读快照。"""
        return self._topology.snapshot()

    def routing_snapshot(self) -> dict:
        """返回路由开关、权限数量与定向回合数量。"""
        if self._routing is None:
            return {"installed": False}
        return self._routing.snapshot()

    def snapshot(self) -> dict:
        """返回拓扑与路由的完整只读快照。"""
        return {
            **self.topology_snapshot(),
            "routing": self.routing_snapshot(),
        }


__all__ = ["Graph"]
