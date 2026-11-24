"""PluginViews：跨域只读端口的组合。

它只保存端口引用，不复制 role/topology/role runtime/scheduler 的状态；插件
读到的永远是各域当前实现。游戏视图返回深拷贝快照，写操作不在这里暴露，
由 runtime 命令相位执行。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Protocol

from conversation.events import EventStream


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

    def get(self, role_id: str) -> Any | None:
        """按 id 取角色运行时。"""
        ...

    def all(self) -> list[Any]:
        """取全部角色运行时。"""
        ...


class SchedulerReadPort(Protocol):
    """调度器的只读端口。"""

    def snapshot(self) -> dict:
        """返回调度器状态快照。"""
        ...

    def queued_turns(self, role_id: str) -> list[Any]:
        """返回某角色排队中的请求。"""
        ...

    def wake(self) -> None:
        """就绪条件变化时触发重扫。"""
        ...


class GameReadPort(Protocol):
    """游戏侧角色已知视图的只读端口。"""

    def role_view(self, role_id: str) -> dict[str, Any] | None:
        """返回角色实际可知的游戏视图，不暴露世界全量状态。"""
        ...


class PluginGameView:
    """插件可见的角色游戏视图投影；缺少游戏端口时返回 None。"""

    def __init__(self, game_input: Any) -> None:
        """绑定游戏输入端口。"""
        self._game_input = game_input

    def role_view(self, role_id: str) -> dict[str, Any] | None:
        """读取角色已知视图。"""
        if self._game_input is None:
            return None
        return copy.deepcopy(self._game_input.get_role_view(role_id))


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

    def queued_turns(self, role_id: str) -> list[Any]:
        """返回某角色排队中的请求。"""
        return self._scheduler.queued_turns(role_id)

    def wake(self) -> None:
        """就绪条件变化时触发重扫（排序/就绪插件使用）。"""
        self._scheduler.wake()


@dataclass(frozen=True)
class PluginViews:
    """插件可依赖的只读视图组合。"""

    roles: RoleReadPort
    topology: TopologyReadPort
    runtimes: RoleRuntimeReadPort
    scheduler: SchedulerReadPort
    game: GameReadPort
    events: EventStream
