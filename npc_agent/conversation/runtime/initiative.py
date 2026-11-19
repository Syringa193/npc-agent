"""显式发起入口：主动发起。

反思/压缩等记忆任务不内置：长期记忆由开发者用 hooks/contributor 扩展，
需要内部回合时可自行注册意图与处理器。主动发起的“要不要发”由 initiate_gate
插件裁决，核心只做预算与准入。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from npc_agent.conversation.plugins.types import InitiateContext
from npc_agent.shared.intent import PRIORITY_INITIATE, TurnIntent
from npc_agent.shared.start_mode import StartMode
from npc_agent.shared.turn import EventDropped, TurnAdmitted, TurnResult

if TYPE_CHECKING:
    from npc_agent.conversation.runtime.runtime import ConversationRuntime


class RoleInitiative:
    def __init__(
        self, runtime: "ConversationRuntime", *, max_initiate_per_role: int = 0
    ) -> None:
        self._runtime = runtime
        self._roles = runtime.roles
        self._max_initiate_per_role = max(0, max_initiate_per_role)
        self._initiate_counts: dict[str, int] = {}

    async def initiate(self, role_id: str, goal: str) -> TurnResult | None:
        role = self._roles.get(role_id)
        role_runtime = self._runtime.get_role_runtime(role_id)
        if role is None or role_runtime is None:
            return None
        intent = TurnIntent.initiate(role_id, goal)
        if role.start_mode is StartMode.OFF or not role_runtime.enabled:
            await self._runtime.events.emit(
                TurnAdmitted(role_id, intent.trigger, False, "start_mode_off")
            )
            return None
        if (
            self._max_initiate_per_role > 0
            and self._initiate_counts.get(role_id, 0) >= self._max_initiate_per_role
        ):
            await self._runtime.events.emit(
                EventDropped(role_id, "initiate_budget", goal)
            )
            return None
        if not await self._runtime.initiate_gate.gate(
            InitiateContext(role_id, goal)
        ):
            await self._runtime.events.emit(
                EventDropped(role_id, "persona_check", goal)
            )
            return None
        self._initiate_counts[role_id] = self._initiate_counts.get(role_id, 0) + 1
        cascade_id = await self._runtime.open_cascade()
        return await role_runtime.submit(
            intent, PRIORITY_INITIATE, cascade_id=cascade_id
        )