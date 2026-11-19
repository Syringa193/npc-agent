"""表层插件拿到的角色只读投影。

投影只暴露配置与视图，不交出活 Role；保存、提交、效果应用等写入口
只存在于 role 域与目标 RoleRuntime。
"""

from __future__ import annotations


class ReadOnlyRole:
    __slots__ = ("_role",)

    def __init__(self, role) -> None:
        self._role = role

    @property
    def id(self) -> str:
        return self._role.id

    @property
    def name(self) -> str:
        return self._role.name

    @property
    def card(self):
        return self._role.card

    @property
    def profile(self):
        return self._role.profile

    @property
    def start_mode(self):
        return self._role.start_mode

    def view(self):
        return self._role.view()


class ReadOnlyRoles:
    """角色目录的只读投影：插件拿不到活 Role。"""

    def __init__(self, roles) -> None:
        self._roles = roles

    def get(self, role_id: str):
        role = self._roles.get(role_id)
        return ReadOnlyRole(role) if role is not None else None

    def all(self) -> list[ReadOnlyRole]:
        return [ReadOnlyRole(role) for role in self._roles.all()]


class ReadOnlyRoleRuntime:
    """角色运行时的只读投影：没有 activate/supersede/apply_effect。"""

    __slots__ = ("_role_runtime",)

    def __init__(self, role_runtime) -> None:
        self._role_runtime = role_runtime

    @property
    def id(self) -> str:
        return self._role_runtime.id

    @property
    def enabled(self) -> bool:
        return self._role_runtime.enabled

    @property
    def state(self):
        return self._role_runtime.state

    @property
    def phase(self):
        return self._role_runtime.phase

    @property
    def activation(self) -> int:
        return self._role_runtime.activation

    @property
    def inbox(self) -> tuple:
        return tuple(self._role_runtime.inbox)

    @property
    def busy(self) -> bool:
        return self._role_runtime.busy

    def snapshot(self) -> dict:
        return self._role_runtime.snapshot()


class ReadOnlyRoleRuntimes:
    def __init__(self, runtime) -> None:
        self._runtime = runtime

    def get(self, role_id: str) -> ReadOnlyRoleRuntime | None:
        role_runtime = self._runtime.get_role_runtime(role_id)
        return (
            ReadOnlyRoleRuntime(role_runtime)
            if role_runtime is not None
            else None
        )

    def all(self) -> list[ReadOnlyRoleRuntime]:
        return [
            ReadOnlyRoleRuntime(role_runtime)
            for role_runtime in self._runtime.all()
        ]
