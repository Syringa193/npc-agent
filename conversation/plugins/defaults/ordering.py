"""调度先后插件：因果就绪（依赖）与全局单飞。

这是“谁先获得执行许可”的横切默认件；会议议程之类的业务发言顺序属于
extension 的编排，不应占用调度规则。排序与就绪是独立接缝：
- 工作元数据 meta 携带 depends_on（turn_id 列表）；
- CausalRule 的 is_ready 要求依赖都已提交，HistoryCommitted 后 wake；
- SerialRule 在有任何在途回合时持留全部新请求，静止后放行（全局单飞）。

也能独立用于纯外部输入：游戏给不同批次打 depends_on 即可获得前后关系。
"""

from __future__ import annotations

from typing import Any

from conversation.turn_events import HistoryCommitted


class CausalRule:
    """依赖就绪规则；排序保持到达顺序。"""

    def __init__(self, committed: set[str]) -> None:
        """绑定已提交 turn_id 集合（由插件维护）。"""
        self._committed = committed

    def order(self, requests):
        """保持到达顺序。"""
        return sorted(requests, key=lambda r: r.token.turn_seq)

    def is_ready(self, request) -> bool:
        """依赖的 turn_id 全部提交后才就绪。"""
        depends_on = request.meta.get("depends_on") or ()
        return all(turn_id in self._committed for turn_id in depends_on)


class SerialRule:
    """全局单飞：有在途回合时持留新请求，静止后放行。"""

    def __init__(self, scheduler_view: Any) -> None:
        """绑定调度器只读视图（读 inflight）。"""
        self._view = scheduler_view

    def order(self, requests):
        """按到达顺序排序。"""
        return sorted(requests, key=lambda r: r.token.turn_seq)

    def is_ready(self, request) -> bool:
        """没有在途回合时放行。"""
        return not self._view.snapshot().get("inflight")


def install_ordering(api: Any) -> None:
    """安装因果依赖规则；提交后唤醒重扫。"""
    committed: set[str] = set()

    def remember(event: HistoryCommitted) -> None:
        """记录已提交回合并唤醒调度。"""
        if event.turn_id:
            committed.add(event.turn_id)
        api.views.scheduler.wake()

    api.on_event(HistoryCommitted, remember)
    api.register_scheduler_readiness(CausalRule(committed).is_ready)


def install_serial(api: Any) -> None:
    """安装全局单飞就绪规则。"""
    api.register_scheduler_readiness(SerialRule(api.views.scheduler).is_ready)
