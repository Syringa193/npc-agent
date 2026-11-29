"""PluginViews：跨域只读端口的组合与角色/运行时只读投影。

它只保存端口引用，不复制 role/topology/role runtime/scheduler 的状态；插件
读到的永远是各域当前实现。游戏视图返回深拷贝快照，写操作不在这里暴露，
由 runtime 命令相位执行。角色读取统一返回 RoleView 快照，运行时可观测状态
返回只读视图；任何写入口（deliver_effect/cancel）都不在投影里。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from conversation.event_stream import EventStream
from conversation.role.types import GameView

if TYPE_CHECKING:
    from conversation.role.manager import RoleManager
    from conversation.role.types import (
        HistoryEntry,
        Record,
        RecordStore,
        RoleView,
        TurnPhase,
    )
    from conversation.runtime import SingleRuntime
    from conversation.runtime.role_runtime import RoleRuntime
    from conversation.types import AdmissionTicket, SlotState


class RoleReadPort(Protocol):
    """角色管理的只读端口。"""

    def get(self, role_id: str) -> Any | None:
        """按 id 取角色视图。"""
        ...

    def all(self) -> list[Any]:
        """取全部角色视图。"""
        ...

    def history(self, role_id: str, limit: int | None = None) -> tuple[Any, ...] | None:
        """取角色历史快照。"""
        ...


class RoleRuntimeReadPort(Protocol):
    """角色运行时的只读端口。"""

    def get(self, role_id: str) -> Any | None:
        """按 id 取角色运行时。"""
        ...

    def all(self) -> list[Any]:
        """取全部角色运行时。"""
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


class SchedulerReadPort(Protocol):
    """调度器的只读端口。"""

    def snapshot(self) -> dict:
        """返回调度器状态快照。"""
        ...

    def queued_tickets(self, role_id: str) -> list[Any]:
        """返回某角色排队中的取餐票。"""
        ...

    def wake(self) -> None:
        """就绪条件变化时触发重扫。"""
        ...


class GameReadPort(Protocol):
    """游戏侧角色已知视图的只读端口。"""

    def role_view(self, role_id: str) -> dict[str, Any] | None:
        """返回角色实际可知的游戏视图，不暴露世界全量状态。"""
        ...


class RoleViews:
    """角色目录的只读投影：插件拿到的是不可变 RoleView 快照。"""

    def __init__(self, roles: "RoleManager") -> None:
        """保存角色管理器。"""
        self._roles = roles

    def get(self, role_id: str) -> "RoleView | None":
        """按 id 返回角色快照；不存在时返回 None。"""
        return self._roles.view(role_id)

    def all(self) -> list["RoleView"]:
        """返回全部角色快照。"""
        return self._roles.views()

    def history(
        self, role_id: str, limit: int | None = None
    ) -> tuple["HistoryEntry", ...] | None:
        """返回角色历史快照；不存在时返回 None。"""
        return self._roles.history(role_id, limit)


class ReadOnlyRoleRuntime:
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
        """当前节点生成版本号。"""
        return self._role_runtime.generation

    @property
    def current_ticket(self) -> "AdmissionTicket | None":
        """当前排队票或活跃 Turn 的票快照；空闲/暂缓时为 None。"""
        return copy.deepcopy(self._role_runtime.current_ticket)

    def snapshot(self) -> dict:
        """返回运行时可观测快照。"""
        return self._role_runtime.snapshot()


class ReadOnlyRoleRuntimes:
    """角色运行时目录的只读投影。"""

    def __init__(self, runtime: "SingleRuntime") -> None:
        """保存对话运行时。"""
        self._runtime = runtime

    def get(self, role_id: str) -> ReadOnlyRoleRuntime | None:
        """按 id 取只读运行时投影。"""
        role_runtime = self._runtime.get_role_runtime(role_id)
        return (
            ReadOnlyRoleRuntime(role_runtime)
            if role_runtime is not None
            else None
        )

    def all(self) -> list[ReadOnlyRoleRuntime]:
        """返回全部只读运行时投影。"""
        return [
            ReadOnlyRoleRuntime(role_runtime)
            for role_runtime in self._runtime.list_role_runtimes()
        ]


class PluginGameView:
    """插件可见的角色游戏视图投影；缺少游戏端口时返回 None。"""

    def __init__(self, game_input: Any) -> None:
        """绑定游戏输入端口。"""
        self._game_input = game_input

    def role_view(self, role_id: str) -> GameView | None:
        """读取角色已知视图。"""
        if self._game_input is None:
            return None
        view = copy.deepcopy(self._game_input.get_role_view(role_id))
        if view is not None and not isinstance(view, GameView):
            raise TypeError("GameInputPort 必须返回 GameView 或 None")
        if view is not None and view.role_id != role_id:
            raise ValueError("GameView.role_id 与请求角色不匹配")
        return view


class TopologyView:
    """拓扑只读视图；增删边走 runtime 门面 / PluginAPI。"""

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
        return self._topology.snapshot()


class SchedulerView:
    """调度器只读视图；排程/取消由 runtime 发起。"""

    def __init__(self, scheduler: Any) -> None:
        """绑定真实调度器。"""
        self._scheduler = scheduler

    def snapshot(self) -> dict:
        """返回调度器快照。"""
        return self._scheduler.snapshot()

    def queued_tickets(self, role_id: str) -> list[Any]:
        """返回某角色排队中的取餐票快照。"""
        return copy.deepcopy(self._scheduler.queued_tickets(role_id))

    def wake(self) -> None:
        """就绪条件变化时触发重扫（排序/就绪插件使用）。"""
        self._scheduler.wake()


class PluginRecords:
    """插件记录接口：顺序读取与追加自定义记录。"""

    def __init__(self, store: "RecordStore") -> None:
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


@dataclass(frozen=True)
class PluginViews:
    """插件可依赖的只读视图组合。"""

    roles: RoleReadPort
    topology: TopologyReadPort
    runtimes: RoleRuntimeReadPort
    scheduler: SchedulerReadPort
    game: GameReadPort
    events: EventStream
    records: PluginRecords
