"""因果调度：依赖就绪、提交唤醒与依赖环防护。

只解释工作元数据 `meta.depends_on`，不解释角色关系或剧情。单角色运行时不
创建本策略；多角色运行时把它作为调度基础规则的一部分显式启用。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from conversation.event_stream import EventStream
from conversation.scheduler.scheduler import Scheduler
from conversation.turn_events import HistoryCommitted, TurnAborted
from conversation.types import Effect, EffectDrop

if TYPE_CHECKING:
    from conversation.types import AdmissionTicket


class CausalRule:
    """依赖就绪规则；排序保持到达顺序。"""

    def __init__(self, committed: set[str]) -> None:
        """绑定已提交 turn_id 集合（由调用方维护）。"""
        self._committed = committed

    def order(
        self, tickets: list["AdmissionTicket"]
    ) -> list["AdmissionTicket"]:
        """保持到达顺序。"""
        return sorted(tickets, key=lambda r: r.token.turn_seq)

    def is_ready(self, ticket: "AdmissionTicket") -> bool:
        """依赖的 turn_id 全部提交后才就绪；非法依赖形状保持持留。"""
        try:
            dependencies = _dependencies(ticket.meta)
        except ValueError:
            return False
        return all(turn_id in self._committed for turn_id in dependencies)


class CausalGuard:
    """在 Effect 路由阶段拒绝会形成环的回合依赖。"""

    def __init__(self) -> None:
        """创建未提交回合的依赖侧表与失败集合。"""
        self._dependencies: dict[str, set[str]] = {}
        self._failed: set[str] = set()

    def route(self, effect: Effect) -> Effect | EffectDrop:
        """记录新依赖；若新边闭合环路则丢弃效果。"""
        origin = str(effect.meta.get("origin_turn_id", ""))
        try:
            dependencies = _dependencies(effect.meta)
        except ValueError:
            return EffectDrop(effect, "dependency_invalid")
        if not origin or not dependencies:
            return effect
        if any(item in self._failed for item in dependencies):
            return EffectDrop(effect, "dependency_aborted")
        if any(self._reaches(item, origin) for item in dependencies):
            return EffectDrop(effect, "causal_cycle")
        self._dependencies.setdefault(origin, set()).update(dependencies)
        return effect

    def commit(self, turn_id: str) -> None:
        """移除已提交回合及其依赖边，避免侧表无限增长。"""
        self._failed.discard(turn_id)
        self._dependencies.pop(turn_id, None)
        for dependencies in self._dependencies.values():
            dependencies.discard(turn_id)

    def abort(self, turn_id: str) -> None:
        """标记依赖失败，保留既有依赖占位以阻止错误放行。"""
        self._failed.add(turn_id)
        self._dependencies.pop(turn_id, None)

    def snapshot(self) -> dict[str, int]:
        """返回依赖侧表规模（观测用）。"""
        return {
            "dependencies": len(self._dependencies),
            "failed": len(self._failed),
        }

    def _reaches(self, start: str, target: str) -> bool:
        """判断依赖图中是否已存在 start 到 target 的路径。"""
        pending = [start]
        seen: set[str] = set()
        while pending:
            current = pending.pop()
            if current == target:
                return True
            if current in seen:
                continue
            seen.add(current)
            pending.extend(self._dependencies.get(current, ()))
        return False


class CausalPolicy:
    """因果策略的状态组合：就绪规则、环防护与提交/中止订阅。"""

    def __init__(
        self, *, wake: Callable[[], None] | None = None
    ) -> None:
        """创建未提交集合、规则与防护。"""
        self._committed: set[str] = set()
        self._rule = CausalRule(self._committed)
        self._guard = CausalGuard()
        self._wake = wake
        self._scheduler: Scheduler | None = None
        self._unsubscribers: list[Callable[[], None]] = []

    # -- 生命周期 --------------------------------------------------------
    def attach(self, scheduler: Scheduler, events: EventStream) -> None:
        """订阅提交/中止事实，并在提交后唤醒调度器。"""
        if self._scheduler is not None:
            raise RuntimeError("CausalPolicy 已经 attach")
        self._scheduler = scheduler
        self._wake = scheduler.wake
        self._unsubscribers = [
            events.on_event(HistoryCommitted, self.on_history_committed),
            events.on_event(TurnAborted, self.on_turn_aborted),
        ]

    def detach(self) -> None:
        """撤销事件订阅。"""
        self._scheduler = None
        for unsubscribe in reversed(self._unsubscribers):
            unsubscribe()
        self._unsubscribers.clear()

    # -- 调度规则 --------------------------------------------------------
    def is_ready(self, ticket: "AdmissionTicket") -> bool:
        """依赖的 turn_id 全部提交后才就绪。"""
        return self._rule.is_ready(ticket)

    def route(self, effect: Effect) -> Effect | EffectDrop:
        """执行依赖环与失败依赖检查。"""
        return self._guard.route(effect)

    def on_history_committed(self, event: HistoryCommitted) -> None:
        """记录已提交回合并唤醒被依赖的排队票。"""
        if event.turn_id:
            self._committed.add(event.turn_id)
            self._guard.commit(event.turn_id)
        if self._wake is not None:
            self._wake()

    def on_turn_aborted(self, event: TurnAborted) -> None:
        """记录中止依赖，阻止新的依赖工作被错误放行。"""
        self._guard.abort(event.turn_id)

    def snapshot(self) -> dict[str, Any]:
        """返回因果策略的观测快照。"""
        return {
            "committed": len(self._committed),
            **self._guard.snapshot(),
        }


def _dependencies(meta: dict[str, Any]) -> tuple[str, ...]:
    """把 meta.depends_on 规范化为非空字符串元组；非法形状按失败处理。"""
    raw = meta.get("depends_on", ())
    if raw is None:
        return ()
    if isinstance(raw, str):
        raw = (raw,)
    if not isinstance(raw, (list, tuple, set, frozenset)):
        raise ValueError("meta.depends_on 必须是字符串或字符串集合")
    if any(not isinstance(item, str) or not item for item in raw):
        raise ValueError("meta.depends_on 只能包含非空 turn_id")
    return tuple(raw)


def install_causal(api: Any) -> None:
    """安装因果 READY、环防护与提交后唤醒。"""
    policy = CausalPolicy(wake=api.views.scheduler.wake)
    api.on_event(HistoryCommitted, policy.on_history_committed)
    api.on_event(TurnAborted, policy.on_turn_aborted)
    api.register_route_middleware(policy.route)
    api.register_scheduler_readiness(policy.is_ready)


__all__ = [
    "CausalGuard",
    "CausalPolicy",
    "CausalRule",
    "install_causal",
]
