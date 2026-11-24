"""装配期通道计划：把游戏提供的拓扑与通道权限绑定在一起。

预设不隐式建图，也不从活角色推断权限。游戏可在打开角色前用本计划声明
边与权限；运行期改边仍走 Pipeline.update_edge，以触发权限更新与取消。
"""

from __future__ import annotations

from typing import Any

from conversation.graph import GraphTopology
from conversation.plugins.defaults.edge_permissions import parse_permission


def permissions_from_cards(cards: list[Any]) -> dict[tuple[str, str], dict]:
    """从角色卡的 influence 配置汇总 (source, target) 权限表。"""
    permissions: dict[tuple[str, str], dict] = {}
    for card in cards:
        influence = (card.plugin_config or {}).get("influence", {})
        for target, config in influence.items():
            permissions[(card.id, str(target))] = parse_permission(config)
    return permissions


class ChannelPlan:
    """装配方持有的拓扑与权限计划；两个容器由游戏显式共同维护。"""

    def __init__(
        self,
        topology: GraphTopology,
        permissions: dict[tuple[str, str], dict],
    ) -> None:
        """绑定拓扑与权限表。"""
        self.topology = topology
        self.permissions = permissions

    @classmethod
    def from_cards(cls, cards: list[Any]) -> "ChannelPlan":
        """从角色卡显式生成通道计划，并为每条权限建立纯通道边。"""
        permissions = permissions_from_cards(cards)
        plan = cls(GraphTopology(), permissions)
        for source, target in permissions:
            plan.add(source, target, **permissions[(source, target)])
        return plan

    def add(self, source: str, target: str, **config: Any) -> None:
        """同时添加边与权限条目。"""
        self.topology.add_edge(source, target)
        self.permissions[(source, target)] = parse_permission(config)

    def remove(self, source: str, target: str) -> None:
        """同时移除边与权限条目。"""
        self.topology.remove_edge(source, target)
        self.permissions.pop((source, target), None)
