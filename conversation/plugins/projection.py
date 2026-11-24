"""表层插件拿到的只读投影。

角色读取统一返回 RoleView 快照；运行时可观测状态返回只读视图。任何写入口
（deliver_effect/cancel）都不在投影里，只存在于 runtime 门面与目标
RoleRuntime。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from conversation.role.types import RoleView


class RoleViews:
    """角色目录的只读投影：插件拿到的是不可变 RoleView 快照。"""

    def __init__(self, roles) -> None:
        """保存角色管理器。"""
        self._roles = roles

    def get(self, role_id: str) -> "RoleView | None":
        """按 id 返回角色快照；不存在时返回 None。"""
        return self._roles.view(role_id)

    def all(self) -> list["RoleView"]:
        """返回全部角色快照。"""
        return self._roles.views()

    def history(self, role_id: str, limit: int | None = None):
        """返回角色历史快照；不存在时返回 None。"""
        return self._roles.history(role_id, limit)


class ReadOnlyRoleRuntime:
    """角色运行时的只读投影：没有 deliver_effect/cancel。"""

    __slots__ = ("_role_runtime",)

    def __init__(self, role_runtime) -> None:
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
        """是否存在在途工作（queued 或 running）。"""
        return self._role_runtime.busy

    @property
    def slot_state(self):
        """IDLE/QUEUED/RUNNING 槽位投影。"""
        return self._role_runtime.slot_state

    @property
    def phase(self):
        """当前回合观测相位。"""
        return self._role_runtime.phase

    @property
    def generation(self) -> int:
        """当前节点生成版本号。"""
        return self._role_runtime.generation

    @property
    def current_request(self):
        """当前排队或运行中的请求；空闲时为 None。"""
        return self._role_runtime.current_request

    def snapshot(self) -> dict:
        """返回运行时可观测快照。"""
        return self._role_runtime.snapshot()


class ReadOnlyRoleRuntimes:
    """角色运行时目录的只读投影。"""

    def __init__(self, runtime) -> None:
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
