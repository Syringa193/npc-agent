"""对话层控制面：启动模式、打断、移除、拓扑变更与可信效果。

控制面由 runtime 持有；写角色状态经 RoleRuntime（唯一桥）。核心不认识
“influence”等插件语义：增删边只发 EdgeChanged，config 由插件解释。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from npc_agent.conversation.runtime.role_runtime import RoleRuntime
from npc_agent.shared.internal_effect import InternalEffect
from npc_agent.shared.inputs import Interrupt, SetStartMode, UpdateEdge
from npc_agent.shared.start_mode import StartMode
from npc_agent.shared.turn import (
    CompensationNeeded,
    EdgeChanged,
    InternalEffectApplied,
    InternalEffectRejected,
    InterruptRequested,
    RolePatched,
    StartModeChanged,
    TargetsReconciled,
    TurnCanceled,
    TurnPhase,
)

if TYPE_CHECKING:
    from npc_agent.conversation.runtime.runtime import ConversationRuntime


class ControlPlane:
    def __init__(self, runtime: "ConversationRuntime") -> None:
        self._runtime = runtime
        self._roles = runtime.roles
        self._scheduler = runtime.scheduler
        self._events = runtime.events

    def _role_runtime(self, role_id: str) -> RoleRuntime | None:
        return self._runtime.get_role_runtime(role_id)

    async def _cancel_role_turns(self, role_runtime: RoleRuntime, reason: str) -> None:
        role_runtime.supersede(reason)
        for entry in self._scheduler.cancel_queued(role_runtime.id):
            await self._events.emit(
                TurnCanceled(role_runtime.id, entry.token.turn_id, TurnPhase.QUEUED, reason)
            )

    async def set_start_mode(self, event: SetStartMode) -> None:
        role_runtime = self._role_runtime(event.role_id)
        if role_runtime is None:
            return None
        role_runtime.set_start_mode(event.mode)
        if event.mode is StartMode.OFF:
            await self._cancel_role_turns(role_runtime, "start_mode_off")
            role_runtime.inbox.clear()
        await self._events.emit(
            StartModeChanged(event.role_id, event.mode.value, event.reason)
        )
        return None

    async def interrupt(self, event: Interrupt) -> None:
        role_runtime = self._role_runtime(event.role_id)
        await self._events.emit(InterruptRequested(event.role_id, event.reason))
        if role_runtime is None:
            return None
        await self._cancel_role_turns(role_runtime, event.reason)
        return None

    async def patch_role(self, event) -> None:
        role_runtime = self._role_runtime(event.role_id)
        if role_runtime is None:
            return None
        applied = role_runtime.apply_patch(event)
        await self._events.emit(
            RolePatched(event.role_id, applied, event.reason)
        )
        return None

    async def despawn(self, event) -> None:
        role = self._roles.get(event.role_id)
        if role is None:
            return None
        role_runtime = self._role_runtime(event.role_id)
        if role_runtime is not None:
            # 提交中的回合无法取消（已写历史/传播）：发补偿事实，游戏侧抑制。
            if role_runtime.phase is TurnPhase.DISPATCHING and role_runtime.current_token is not None:
                await self._events.emit(
                    CompensationNeeded(
                        event.role_id,
                        "despawn_postcommit",
                        role_runtime.current_token.turn_id,
                        event.reason,
                    )
                )
            await self._cancel_role_turns(role_runtime, "role_despawned")
        await self._runtime.lifecycle.remove(event.role_id, event.reason)
        return None

    async def update_edge(self, event: UpdateEdge) -> None:
        if event.config is None:
            self._runtime.topology.remove_edge(event.source_id, event.target_id)
        else:
            self._runtime.topology.add_edge(event.source_id, event.target_id)
        edge_event = EdgeChanged(
            event.source_id, event.target_id, event.config, event.reason
        )
        affected = self._runtime.plugins.reconcile_targets_for(edge_event)
        await self._events.emit(edge_event)
        if affected:
            await self.reconcile_targets(
                affected, f"graph_updated:{event.reason or event.source_id}"
            )
        return None

    async def reconcile_targets(self, target_ids: list[str], reason: str) -> None:
        for target_id in target_ids:
            role_runtime = self._role_runtime(target_id)
            if role_runtime is None:
                continue
            await self._cancel_role_turns(role_runtime, reason)
            role_runtime.inbox.clear()
        await self._events.emit(TargetsReconciled(tuple(target_ids), reason))

    async def apply_trusted_effect(self, effect: InternalEffect) -> bool:
        """游戏侧可信效果：绕过插件权限，直接经目标 RoleRuntime 应用。"""
        role_runtime = self._role_runtime(effect.target_id)
        if role_runtime is None:
            await self._events.emit(
                InternalEffectRejected(effect, "unknown_target", "")
            )
            return False
        if effect.kind == "cancel":
            ok = role_runtime.current_token is not None or bool(
                self._scheduler.queued_turns(role_runtime.id)
            )
            if not ok:
                await self._events.emit(
                    InternalEffectRejected(effect, "target_idle", "")
                )
                return False
            await self._cancel_role_turns(role_runtime, f"canceled_by:{effect.source_id}")
        else:
            ok, reason = role_runtime.apply_effect(effect)
            if not ok:
                await self._events.emit(
                    InternalEffectRejected(effect, reason, "")
                )
                return False
        await self._events.emit(InternalEffectApplied(effect, ""))
        return True