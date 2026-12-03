"""装配期通道计划：记录显式边与权限，实际建图交给 runtime。

预设不隐式建图，也不从活角色推断权限。游戏先构造 ChannelPlan（纯边/权限数据），
再通过 runtime/session 的 update_edge 逐条建图；运行期改边仍走同一入口，不能
绕过对账。卡片→权限的提取是游戏侧资产约定，不属于框架合同。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ChannelPlan:
    """装配阶段持有的纯数据计划：边列表 + 原始权限表，不持有拓扑对象。"""

    permissions: dict[tuple[str, str], dict] = field(default_factory=dict)
    edges: list[tuple[str, str, dict]] = field(default_factory=list)

    def add(self, source: str, target: str, **config: Any) -> None:
        """添加一条边与对应权限配置；同一 source/target 以最后一次为准。"""
        self.edges = [
            (s, t, c) for s, t, c in self.edges if (s, t) != (source, target)
        ]
        self.edges.append((source, target, dict(config)))
        self.permissions[(source, target)] = dict(config)

    def remove(self, source: str, target: str) -> None:
        """移除一条边与权限条目。"""
        self.edges = [
            (s, t, c) for s, t, c in self.edges if (s, t) != (source, target)
        ]
        self.permissions.pop((source, target), None)


class ChannelTarget(Protocol):
    """能逐条应用通道计划的 runtime/session 门面。"""

    async def update_edge(
        self,
        source_id: str,
        target_id: str,
        config: dict | None = None,
        reason: str = "",
    ) -> None:
        """增删一条通道边；config=None 表示删除。"""
        ...


async def apply_channel_plan(target: ChannelTarget, plan: ChannelPlan) -> None:
    """通过 runtime/session 的 update_edge 应用计划中的边。"""
    for source, target_id, config in plan.edges:
        await target.update_edge(source, target_id, config)