"""PluginViews：跨域只读端口的组合与角色/运行时只读投影。

它只保存端口引用，不复制 role/topology/role runtime/scheduler 的状态；插件
读到的永远是各域当前实现。游戏视图返回深拷贝快照；角色读取统一返回 RoleView
快照，运行时可观测状态返回只读视图。记录接口是显式插件写入端口，其它写操作
（deliver_effect/cancel）仍走 runtime 门面。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from conversation.role.types import RoleViewOptions
from conversation.types import GameView, InspectionSnapshot

if TYPE_CHECKING:
    from conversation.role.manager import RoleManager
    from conversation.role.protocols import StoreProtocol
    from conversation.role.types import (
        HistoryEntry,
        Record,
        RoleView,
        TurnPhase,
    )
    from conversation.runtime import SingleRuntime
    from conversation.runtime.role_runtime import RoleRuntime
    from conversation.types import AdmissionTicket, SlotState


class RoleReadPort(Protocol):
    """角色目录的只读端口；与 RoleViewSet 的快照读取面一致。"""

    def get(self, role_id: str) -> "RoleView | None":
        """按 id 返回角色快照；不存在时返回 None。"""
        ...

    def all(self) -> list["RoleView"]:
        """返回全部角色快照。"""
        ...

    def history(
        self, role_id: str, limit: int | None = None
    ) -> tuple["HistoryEntry", ...] | None:
        """返回角色历史快照；不存在时返回 None。"""
        ...


class TopologyReadPort(Protocol):
    """拓扑的只读端口。"""

    def members(self) -> tuple[str, ...]:
        """返回全部成员 id。"""
        ...

    def out_edges(self, source_id: str) -> list[Any]:
        """返回某角色的出边。"""
        ...

    def edge(self, source_id: str, target_id: str) -> Any | None:
        """返回一条边；不存在时返回 None。"""
        ...


class RoleRuntimeReadPort(Protocol):
    """角色运行时的只读端口。"""

    def get(self, role_id: str) -> "RoleRuntimeView | None":
        """按 id 取角色运行时只读投影。"""
        ...

    def all(self) -> list["RoleRuntimeView"]:
        """取全部角色运行时只读投影。"""
        ...


class SchedulerReadPort(Protocol):
    """调度器的只读端口。"""

    def snapshot(self) -> dict:
        """返回调度器状态快照。"""
        ...

    @property
    def inflight_count(self) -> int:
        """返回占槽执行中的票数。"""
        ...

    def queued_tickets(self, role_id: str) -> list[Any]:
        """返回某角色排队中的取餐票。"""
        ...

    def wake(self) -> None:
        """就绪条件变化时触发重扫。"""
        ...


class GameReadPort(Protocol):
    """游戏侧角色已知视图的只读端口。"""

    def role_view(self, role_id: str) -> GameView | None:
        """返回角色实际可知的游戏视图，不暴露世界全量状态。"""
        ...


class RoleViewSet:
    """角色目录的只读投影：插件拿到的是不可变 RoleView 快照。"""

    def __init__(self, roles: "RoleManager") -> None:
        """保存角色管理器。"""
        self._roles = roles

    def get(self, role_id: str) -> "RoleView | None":
        """按 id 返回角色快照；不存在时返回 None。"""
        return self._roles.view(role_id)

    def all(self) -> list["RoleView"]:
        """返回全部角色快照。"""
        views = (self._roles.view(role_id) for role_id in self._roles.ids())
        return [view for view in views if view is not None]

    def history(
        self, role_id: str, limit: int | None = None
    ) -> tuple["HistoryEntry", ...] | None:
        """返回角色历史快照；不存在时返回 None。"""
        view = self._roles.view(
            role_id,
            RoleViewOptions(include_history=True, history_limit=limit),
        )
        return view.history if view is not None else None


class TopologyView:
    """拓扑只读视图；增删边只走 runtime 门面。"""

    def __init__(self, topology: Any) -> None:
        """绑定真实拓扑。"""
        self._topology = topology

    def members(self) -> tuple[str, ...]:
        """返回全部成员 id。"""
        return self._topology.members()

    def out_edges(self, source_id: str) -> list[Any]:
        """返回某角色的出边。"""
        return self._topology.out_edges(source_id)

    def edge(self, source_id: str, target_id: str) -> Any | None:
        """返回一条边；不存在时返回 None。"""
        return self._topology.edge(source_id, target_id)

    def snapshot(self) -> dict:
        """返回拓扑快照。"""
        return self._topology.topology_snapshot()


class RoleRuntimeView:
    """角色运行时的只读投影：没有 deliver_effect/cancel。"""

    __slots__ = ("_role_runtime",)

    def __init__(self, role_runtime: "RoleRuntime") -> None:
        """保存目标角色运行时。"""
        self._role_runtime = role_runtime

    @property
    def id(self) -> str:
        """角色 id。"""
        return self._role_runtime.id

    @property
    def enabled(self) -> bool:
        """角色运行时是否启用。"""
        return self._role_runtime.enabled

    @property
    def busy(self) -> bool:
        """是否存在取餐票或活跃 Turn；单独 pending 不算占用调度。"""
        return self._role_runtime.busy

    @property
    def slot_state(self) -> "SlotState":
        """IDLE/PENDING/QUEUED/RUNNING 准入投影。"""
        return self._role_runtime.slot_state

    @property
    def phase(self) -> "TurnPhase":
        """当前回合观测相位。"""
        return self._role_runtime.phase

    @property
    def generation(self) -> int:
        """当前节点准入代号。"""
        return self._role_runtime.generation

    @property
    def current_ticket(self) -> "AdmissionTicket | None":
        """当前排队票或活跃 Turn 的票快照；空闲/暂缓时为 None。"""
        return copy.deepcopy(self._role_runtime.current_ticket)

    def snapshot(self) -> dict:
        """返回运行时可观测快照。"""
        return self._role_runtime.snapshot()


class RoleRuntimeViewSet:
    """角色运行时目录的只读投影。"""

    def __init__(self, runtime: "SingleRuntime") -> None:
        """保存对话运行时。"""
        self._runtime = runtime

    def get(self, role_id: str) -> RoleRuntimeView | None:
        """按 id 取只读运行时投影。"""
        role_runtime = self._runtime.get_role_runtime(role_id)
        return (
            RoleRuntimeView(role_runtime)
            if role_runtime is not None
            else None
        )

    def all(self) -> list[RoleRuntimeView]:
        """返回全部只读运行时投影。"""
        return [
            RoleRuntimeView(role_runtime)
            for role_runtime in self._runtime.list_role_runtimes()
        ]


class SchedulerView:
    """调度器只读视图；排程/取消由 runtime 发起。"""

    def __init__(self, scheduler: Any) -> None:
        """绑定真实调度器。"""
        self._scheduler = scheduler

    def snapshot(self) -> dict:
        """返回调度器快照。"""
        return self._scheduler.snapshot()

    @property
    def inflight_count(self) -> int:
        """返回占槽执行中的票数。"""
        return self._scheduler.inflight_count

    def queued_tickets(self, role_id: str) -> list[Any]:
        """返回某角色排队中的取餐票快照。"""
        return copy.deepcopy(self._scheduler.queued_tickets(role_id))

    def wake(self) -> None:
        """就绪条件变化时触发重扫（排序/就绪插件使用）。"""
        self._scheduler.wake()


class PluginGameView:
    """插件可见的角色游戏视图投影；缺少游戏端口时返回 None。"""

    def __init__(self, game_input: Any) -> None:
        """绑定游戏输入端口。"""
        self._game_input = game_input

    def role_view(self, role_id: str) -> GameView | None:
        """读取角色已知视图的深拷贝快照。"""
        view = read_role_game_view(self._game_input, role_id)
        return copy.deepcopy(view) if view is not None else None


class PluginRecords:
    """插件记录接口：只暴露顺序读取与追加，不暴露 clear/save 等管理操作。"""

    def __init__(self, store: "StoreProtocol") -> None:
        """绑定记录存储。"""
        self._store = store

    def append(self, kind: str, data: Any) -> "Record":
        """追加一条插件记录。"""
        return self._store.append(kind, data)

    def read(
        self,
        *,
        after_seq: int = 0,
        limit: int | None = None,
        kind: str | None = None,
    ) -> list["Record"]:
        """按顺序读取记录。"""
        return self._store.read(
            after_seq=after_seq,
            limit=limit,
            kind=kind,
        )


def read_role_game_view(game_input: Any, role_id: str) -> GameView | None:
    """从游戏输入端口读取并校验角色已知视图。

    端口缺少读取能力或返回 None 时安静跳过；返回类型或 role_id 不符属于
    适配器违约，直接抛错。trigger 投影与插件视图共用这一份边界校验。
    """
    get_view = getattr(game_input, "get_role_view", None)
    if not callable(get_view):
        return None
    view = get_view(role_id)
    if view is None:
        return None
    if not isinstance(view, GameView):
        raise TypeError("GameInputPort 必须返回 GameView 或 None")
    if view.role_id != role_id:
        raise ValueError("GameView.role_id 与请求角色不匹配")
    return view


def build_inspection_snapshot(runtime: "SingleRuntime") -> InspectionSnapshot:
    """把 runtime 现有快照投影为稳定观察合同。"""
    raw = runtime.snapshot()
    roles: list[dict[str, Any]] = []
    for role_id in sorted(raw.get("runtimes", {})):
        item = raw["runtimes"][role_id]
        pending = item.get("pending")
        roles.append(
            {
                "role_id": role_id,
                "enabled": bool(item.get("enabled")),
                "busy": item.get("slot_state") in {"queued", "running"},
                "slot_state": item.get("slot_state", ""),
                "phase": item.get("phase", ""),
                "turn_id": item.get("turn_id", ""),
                "ticket_id": item.get("ticket_id", ""),
                "pending": copy.deepcopy(pending),
                "knowledge_upto": item.get("knowledge_upto", 0),
            }
        )
    graph = raw.get("graph", {})
    topology = {
        "members": list(graph.get("members", [])),
        "edges": copy.deepcopy(graph.get("edges", [])),
    }
    scheduler_raw = raw.get("scheduler", {})
    scheduler = {
        "limit": scheduler_raw.get("limit", 0),
        "inflight": len(scheduler_raw.get("inflight", [])),
        "queued": copy.deepcopy(scheduler_raw.get("queued", [])),
        "max_queued": scheduler_raw.get("max_queued"),
        "queue_policy": scheduler_raw.get("queue_policy", ""),
        "queue_dropped": scheduler_raw.get("queue_dropped", 0),
    }
    return InspectionSnapshot(
        roles=roles,
        topology=topology,
        scheduler=scheduler,
        usage=copy.deepcopy(raw.get("usage", {})),
        recovery=copy.deepcopy(raw.get("recovery", {})),
    )


@dataclass(frozen=True)
class PluginViews:
    """插件可依赖的只读视图组合；records 是唯一的显式写入端口。"""

    roles: RoleReadPort
    topology: TopologyReadPort
    runtimes: RoleRuntimeReadPort
    scheduler: SchedulerReadPort
    game: GameReadPort
    records: PluginRecords
