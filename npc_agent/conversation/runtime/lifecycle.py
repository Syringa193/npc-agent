"""角色生命周期：打开、移除、图构建器装配。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from npc_agent.conversation.scheduler.request import QueuePolicy
from npc_agent.shared.turn import RoleDespawned, RoleSpawned

if TYPE_CHECKING:
    from npc_agent.conversation.runtime.runtime import ConversationRuntime
    from npc_agent.conversation.role.profile import RoleProfile
    from npc_agent.conversation.role.role import Role


class RoleLifecycle:
    def __init__(self, runtime: "ConversationRuntime") -> None:
        self._runtime = runtime

    async def open(self, profile: "RoleProfile") -> "Role":
        runtime = self._runtime
        existing = runtime.roles.get(profile.card.id)
        role = runtime.roles.open(profile)
        role_runtime = runtime._create_role_runtime(role)
        runtime._runtimes[role.id] = role_runtime
        runtime.topology.add_member(role.id)
        runtime.scheduler.ensure_role(
            role.id, QueuePolicy.from_dict(role.card.queue_config)
        )
        for builder in list(runtime._graph_builders):
            builder(role, runtime.topology)
        if existing is None:
            await runtime.events.emit(RoleSpawned(role.id))
        return role

    async def remove(self, role_id: str, reason: str = "") -> None:
        runtime = self._runtime
        role_runtime = runtime.get_role_runtime(role_id)
        if role_runtime is not None:
            role_runtime.supersede("role_despawned")
            runtime.topology.remove_member(role_id)
            runtime._runtimes.pop(role_id, None)
        runtime.scheduler.leave(role_id)
        runtime.roles.close(role_id)
        await runtime.events.emit(RoleDespawned(role_id, reason))
