"""PluginViews：跨域只读端口的组合。

它只保存端口引用，不复制 role/topology/role runtime/scheduler 的状态；插件
读到的永远是各域当前实现。写操作不在这里暴露，由 runtime 的命令相位执行。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from npc_agent.shared.events import EventStream


class RoleReadPort(Protocol):
    def get(self, role_id: str) -> Any | None: ...
    def all(self) -> list[Any]: ...


class TopologyReadPort(Protocol):
    def members(self) -> tuple[str, ...]: ...
    def out_edges(self, source_id: str) -> list[Any]: ...
    def edge(self, source_id: str, target_id: str) -> Any | None: ...


class RoleRuntimeReadPort(Protocol):
    def get(self, role_id: str) -> Any | None: ...
    def all(self) -> list[Any]: ...


class SchedulerReadPort(Protocol):
    def snapshot(self) -> dict: ...
    def queued_turns(self, role_id: str) -> list[Any]: ...


class TopologyView:
    """拓扑只读视图；增删边走 PluginAPI / ControlPlane。"""

    def __init__(self, topology: Any) -> None:
        self._topology = topology

    def members(self) -> tuple[str, ...]:
        return self._topology.members()

    def out_edges(self, source_id: str) -> list[Any]:
        return self._topology.out_edges(source_id)

    def edge(self, source_id: str, target_id: str) -> Any | None:
        return self._topology.edge(source_id, target_id)

    def snapshot(self) -> dict:
        return self._topology.snapshot()


class SchedulerView:
    """调度器只读视图；排程/取消由 runtime 发起。"""

    def __init__(self, scheduler: Any) -> None:
        self._scheduler = scheduler

    def snapshot(self) -> dict:
        return self._scheduler.snapshot()

    def queued_turns(self, role_id: str) -> list[Any]:
        return self._scheduler.queued_turns(role_id)

    @property
    def steps(self) -> int:
        return self._scheduler.steps


class ClockView:
    """时间只读视图；epoch/activation 只由 runtime 递增。"""

    def __init__(self, clock: Any) -> None:
        self._clock = clock

    @property
    def current(self) -> int:
        return self._clock.current

    def activation(self, role_id: str) -> int:
        return self._clock.activation(role_id)

    def snapshot(self) -> dict:
        return self._clock.snapshot()


@dataclass(frozen=True)
class PluginViews:
    roles: RoleReadPort
    topology: TopologyReadPort
    runtimes: RoleRuntimeReadPort
    scheduler: SchedulerReadPort
    events: EventStream
    clock: Any
